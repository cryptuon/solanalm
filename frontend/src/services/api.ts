import axios from 'axios';

export function getOperatorToken(): string {
  return sessionStorage.getItem('node_admin_token') || '';
}

export function setOperatorToken(token: string): void {
  sessionStorage.setItem('node_admin_token', token);
}

const api = axios.create({
  baseURL: '',
  timeout: 30000,
  headers: {
    'Content-Type': 'application/json',
  },
});

// Request interceptor
api.interceptors.request.use(
  (config) => {
    const target = new URL(api.getUri(config), window.location.href);
    const token = getOperatorToken();
    if (token && target.origin === window.location.origin && target.pathname.startsWith('/api/v1/node/')) {
      config.headers.Authorization = `Bearer ${token}`;
    }
    return config;
  },
  (error) => {
    return Promise.reject(error);
  }
);

// Response interceptor
api.interceptors.response.use(
  (response) => response,
  (error) => {
    if (error.response?.status === 401) {
      // Handle unauthorized
      console.error('Operator authentication failed. Re-enter NODE_ADMIN_TOKEN.');
    }
    return Promise.reject(error);
  }
);

export default api;
