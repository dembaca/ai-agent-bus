import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

// Served from https://dembaca.github.io/choirbus/ (GitHub Pages).
export default defineConfig({
  base: '/choirbus/',
  plugins: [react()],
  build: {
    outDir: 'dist',
    emptyOutDir: true,
    // Two pages: what a release can do (index.html) and the plan (target.html),
    // relative to the site root, where the npm scripts run.
    rollupOptions: { input: { main: 'index.html', target: 'target.html' } },
  },
})
