import { readFileSync } from 'node:fs';
import { defineConfig } from 'vite';

// Dedicated loopback-only HTTPS preview for disposable CI. Not deployment config.
export default defineConfig({
  preview: {
    host: '127.0.0.1',
    port: 18444,
    strictPort: true,
    https: {
      key: readFileSync(process.env.MAW_IAM_TEST_DIR + '/tls.key'),
      cert: readFileSync(process.env.MAW_IAM_TEST_DIR + '/tls.crt'),
    },
    proxy: {
      '/api/v1': { target: 'http://127.0.0.1:18080', changeOrigin: true },
    },
  },
});
