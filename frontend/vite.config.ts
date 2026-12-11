import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';

// The API has no CORS, so the browser must reach it on the same origin.
// In dev, Vite forwards /v1 and /health to the backend. In production, use frontend/nginx.conf.
const API = process.env.ASTRAX_API ?? 'http://127.0.0.1:8000';

export default defineConfig({
  plugins: [react()],
  server: {
    port: 5173,
    proxy: { '/v1': { target: API, changeOrigin: true }, '/health': { target: API, changeOrigin: true } },
  },
  preview: {
    port: 4173,
    proxy: { '/v1': { target: API, changeOrigin: true }, '/health': { target: API, changeOrigin: true } },
  },
});
