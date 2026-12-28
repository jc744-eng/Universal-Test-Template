import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'
import { bundleLicenses } from './bundle-licenses.mjs'

export default defineConfig({
  base: './',
  build: { manifest: 'entrypoints.json', rollupOptions: { input: ['index.html', 'workspace.html'] } },
  plugins: [vue(), bundleLicenses()],
  css: { postcss: { plugins: [] } },
  server: {
    fs: { allow: [process.cwd()] },
    port: 5173,
    proxy: {
      '/guide': 'http://127.0.0.1:8020',
      '/api': {
        target: 'http://127.0.0.1:8020',
        // Keep the browser's local Host for the same-origin desktop picker.
        changeOrigin: false,
      },
    },
  },
})
