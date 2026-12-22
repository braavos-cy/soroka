import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

const LOCAL = ['127.0.0.1', '::1', '::ffff:127.0.0.1']

export default defineConfig({
  plugins: [react()],
  server: {
    proxy: {
      '/api': {
        // the default is the API without login (docker-compose.local.yml); API_PROXY=https://localhost:8443: with login
        target: process.env.API_PROXY ?? 'http://127.0.0.1:8001', secure: false,
        // without login only for this computer, also when Vite is started with --host (false: answered 404)
        bypass: (req) => (process.env.API_PROXY || LOCAL.includes(req.socket.remoteAddress ?? '') ? undefined : false),
      },
    },
  },
})
