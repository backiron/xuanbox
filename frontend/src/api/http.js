import axios from 'axios'

export const http = axios.create({
  baseURL: import.meta.env.VITE_API_BASE_URL || '/api/v1',
  timeout: 30000
})

let refreshPromise = null

function isAuthRequest(url = '') {
  return url.startsWith('/auth/login') || url.startsWith('/auth/admin-login') || url.startsWith('/auth/refresh')
}

function decodeJwtPayload(token) {
  try {
    const payload = token.split('.')[1]
    const normalized = payload.replace(/-/g, '+').replace(/_/g, '/')
    const padded = normalized.padEnd(Math.ceil(normalized.length / 4) * 4, '=')
    return JSON.parse(window.atob(padded))
  } catch {
    return null
  }
}

function shouldRefreshAccessToken(token) {
  const payload = decodeJwtPayload(token)
  if (!payload?.exp) return false
  const refreshWindowSeconds = 45
  return payload.exp <= Math.floor(Date.now() / 1000) + refreshWindowSeconds
}

const REFRESH_LOCK = 'xb-token-refresh'

function storedTokens() {
  return {
    access_token: localStorage.getItem('xb_access_token'),
    refresh_token: localStorage.getItem('xb_refresh_token'),
    client_type: localStorage.getItem('xb_client_type') || 'user_app'
  }
}

function sleep(ms) {
  return new Promise((resolve) => window.setTimeout(resolve, ms))
}

// The server said this sign-in is over. Anything else (no network, a restart, a timeout) is temporary
// and must not sign the person out: they may be in the middle of writing something.
function signInEnded(error) {
  return error?.signInEnded === true
}

async function exchangeTokens(staleAccessToken) {
  // Another tab may have renewed the sign-in while this one waited; then use what it stored.
  const before = storedTokens()
  if (!before.refresh_token) {
    throw Object.assign(new Error('Signed out'), { signInEnded: true })
  }
  if (before.access_token && before.access_token !== staleAccessToken && !shouldRefreshAccessToken(before.access_token)) {
    return before
  }
  try {
    const response = await axios.post('/auth/refresh', { refresh_token: before.refresh_token }, {
      baseURL: http.defaults.baseURL,
      timeout: http.defaults.timeout
    })
    const tokens = response.data.data
    localStorage.setItem('xb_access_token', tokens.access_token)
    localStorage.setItem('xb_refresh_token', tokens.refresh_token)
    localStorage.setItem('xb_client_type', tokens.client_type || 'user_app')
    return tokens
  } catch (error) {
    if (error?.response?.status !== 401) throw error
    // Refused: either the sign-in really ended, or another tab used the same token a moment earlier
    // (browsers without cross-tab locks, e.g. plain http on a home network). Give that tab a moment to store its result.
    for (let attempt = 0; attempt < 4; attempt += 1) {
      const now = storedTokens()
      if (now.refresh_token && now.refresh_token !== before.refresh_token && now.access_token) return now
      await sleep(250)
    }
    throw Object.assign(error, { signInEnded: true })
  }
}

async function refreshTokens(staleAccessToken) {
  // One renewal at a time: within this tab through the shared promise, across tabs through a browser lock.
  refreshPromise ||= (
    window.navigator?.locks?.request
      ? window.navigator.locks.request(REFRESH_LOCK, () => exchangeTokens(staleAccessToken))
      : exchangeTokens(staleAccessToken)
  ).finally(() => {
    refreshPromise = null
  })
  return refreshPromise
}

function clearAuthAndRedirect() {
  localStorage.removeItem('xb_access_token')
  localStorage.removeItem('xb_refresh_token')
  localStorage.removeItem('xb_client_type')
  const isAdminArea = window.location.pathname.startsWith('/admin')
  const isPublic = window.location.pathname.startsWith('/drop/public/') || window.location.pathname.startsWith('/public-share/')
  if (!window.location.pathname.startsWith('/login') && !isAdminArea && !isPublic) {
    window.location.href = '/login'
  } else if (isAdminArea && window.location.pathname !== '/admin') {
    window.location.href = '/admin'
  }
}

http.interceptors.request.use(async (config) => {
  const token = localStorage.getItem('xb_access_token')
  const refreshToken = localStorage.getItem('xb_refresh_token')
  const url = config.url || ''
  let accessToken = token

  if (accessToken && refreshToken && !isAuthRequest(url) && shouldRefreshAccessToken(accessToken)) {
    try {
      const tokens = await refreshTokens(accessToken)
      accessToken = tokens.access_token
    } catch (error) {
      if (signInEnded(error)) {
        clearAuthAndRedirect()
        accessToken = null
      }
      // Otherwise the server could not be reached: send the request with the token we have and let it fail on its own.
    }
  }

  if (accessToken) {
    config.headers.Authorization = `Bearer ${accessToken}`
  }
  return config
})

http.interceptors.response.use(
  (response) => response,
  async (error) => {
    const originalRequest = error.config
    const status = error.response?.status
    const refreshToken = localStorage.getItem('xb_refresh_token')
    const authRequest = isAuthRequest(originalRequest?.url)
    const currentAccessToken = localStorage.getItem('xb_access_token')
    const requestAccessToken = originalRequest?.headers?.Authorization?.replace('Bearer ', '')

    if (status === 401 && currentAccessToken && requestAccessToken && currentAccessToken !== requestAccessToken && !originalRequest?._retry) {
      originalRequest._retry = true
      originalRequest.headers.Authorization = `Bearer ${currentAccessToken}`
      return http(originalRequest)
    }

    if (status !== 401 || !refreshToken || originalRequest?._retry || authRequest) {
      if (status === 401 && !authRequest) {
        clearAuthAndRedirect()
      }
      return Promise.reject(error)
    }

    originalRequest._retry = true
    let tokens
    try {
      tokens = await refreshTokens(requestAccessToken)
    } catch (refreshError) {
      if (signInEnded(refreshError)) clearAuthAndRedirect()
      return Promise.reject(refreshError)
    }
    originalRequest.headers.Authorization = `Bearer ${tokens.access_token}`
    return http(originalRequest)
  }
)
