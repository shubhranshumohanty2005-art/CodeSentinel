// Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
// Proprietary and confidential. See LICENSE and TERMS.md.

import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'
import obfuscatorPlugin from 'vite-plugin-javascript-obfuscator'
import { existsSync, readdirSync, readFileSync, statSync, writeFileSync } from 'fs'
import { join, resolve } from 'path'
import { brotliCompressSync, constants as zlibConstants, gzipSync } from 'zlib'

// Use parent dir for .env files when running locally (Docker),
// but fall back to default (cwd) for Render / CI builds.
const parentEnv = resolve(__dirname, '..')
const useParentEnv = existsSync(resolve(parentEnv, '.env'))

const COMPRESSIBLE_EXTS = ['.js', '.css', '.html', '.svg', '.json']

function precompressDistPlugin() {
  return {
    name: 'precompress-dist',
    apply: 'build',
    closeBundle() {
      const distDir = resolve(__dirname, 'dist')
      if (!existsSync(distDir)) return

      const walk = (dir) => {
        for (const entry of readdirSync(dir)) {
          const full = join(dir, entry)
          const st = statSync(full)
          if (st.isDirectory()) {
            walk(full)
          } else if (
            st.size > 1024 &&
            COMPRESSIBLE_EXTS.some((ext) => entry.endsWith(ext))
          ) {
            const buf = readFileSync(full)
            writeFileSync(`${full}.gz`, gzipSync(buf, { level: 9 }))
            writeFileSync(
              `${full}.br`,
              brotliCompressSync(buf, {
                params: { [zlibConstants.BROTLI_PARAM_QUALITY]: 11 },
              })
            )
          }
        }
      }

      walk(distDir)
    },
  }
}

export default defineConfig(({ command }) => ({
  envDir: useParentEnv ? parentEnv : undefined,
  esbuild:
    command === 'build'
      ? {
          drop: ['console', 'debugger'],
          legalComments: 'none',
        }
      : undefined,
  plugins: [
    react(),
    // CSP-safe targeted obfuscation for small, non-vendor API & auth helpers only.
    // Avoids selfDefending, debugProtection, deadCodeInjection, controlFlowFlattening,
    // and eval/Function so strict CSP and entry-bundle performance remain intact.
    obfuscatorPlugin({
      apply: 'build',
      include: [
        /src[\\/]api[\\/]client\.js$/,
        /src[\\/]utils[\\/](?:authRetry|aiConsent|coldStart|sseStream)\.js$/,
      ],
      exclude: [
        /node_modules/,
        /three/,
        /firebase/,
        /markdown/,
        /framer-motion/,
        /vendor/,
      ],
      options: {
        compact: true,
        controlFlowFlattening: false,
        deadCodeInjection: false,
        debugProtection: false,
        selfDefending: false,
        disableConsoleOutput: false,
        stringArray: true,
        stringArrayEncoding: ['base64'],
        stringArrayThreshold: 0.75,
        splitStrings: false,
        sourceMap: false,
      },
    }),
    precompressDistPlugin(),
  ],
  server: {
    host: '0.0.0.0',
    port: 5173,
    watch: {
      usePolling: true,
    },
    proxy: {
      '/api': {
        target: 'http://backend:8000',
        changeOrigin: true,
      },
    },
  },
  build: {
    outDir: 'dist',
    // Never emit .js.map files in production builds (Vercel serves dist/assets/ publicly)
    sourcemap: false,
    // Explicit esbuild minification with mangled identifiers (and console/debugger stripped above)
    minify: 'esbuild',
    rollupOptions: {
      output: {
        manualChunks(id) {
          if (id.includes('node_modules')) {
            if (id.includes('three') || id.includes('@react-three')) {
              return 'three'
            }
            if (id.includes('framer-motion')) {
              return 'framer-motion'
            }
            if (id.includes('@tanstack/react-query') || id.includes('@tanstack/query')) {
              return 'react-query'
            }
            if (id.includes('firebase')) {
              return 'firebase'
            }
            if (
              id.includes('react-markdown') ||
              id.includes('react-syntax-highlighter') ||
              id.includes('remark') ||
              id.includes('rehype') ||
              id.includes('micromark') ||
              id.includes('unified') ||
              id.includes('refractor') ||
              id.includes('prismjs')
            ) {
              return 'markdown'
            }
            if (
              id.includes('react-dom') ||
              id.includes('react-router') ||
              id.includes('axios') ||
              /[\\/]react[\\/]/.test(id)
            ) {
              return 'vendor'
            }
          }
          if (id.includes('src/queryClient') || id.includes('src/hooks/useRepos')) {
            return 'react-query'
          }
          return undefined
        },
      },
    },
  },
}))
