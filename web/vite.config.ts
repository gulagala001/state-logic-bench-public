import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'
import tailwindcss from '@tailwindcss/vite'
import { liveActiveResults } from './scripts/liveActiveResults.mjs'

export default defineConfig({
  base: './',
  plugins: [react(), tailwindcss(), liveActiveResults()],
  build: {
    rollupOptions: {
      output: {
        manualChunks: { react: ['react', 'react-dom/client'] },
      },
    },
  },
})
