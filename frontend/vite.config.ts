import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'
import tailwindcss from '@tailwindcss/vite'

const port = Number(process.env.PW_PORT || 8765)

export default defineConfig({
  plugins: [react(), tailwindcss()],
  server: {
    port: 5173,
    strictPort: true,
    proxy: {
      '/api': {
        target: 'http://127.0.0.1:' + port,
        changeOrigin: true,
      },
      '/ws': {
        target: 'ws://127.0.0.1:' + port,
        ws: true,
      },
    },
  },
})
