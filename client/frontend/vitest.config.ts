import { defineConfig } from 'vitest/config'

// Unit tests for the page's plain modules (markdown, run events, notices, formatting); no window.
export default defineConfig({
  test: {
    include: ['tests/**/*.test.ts'],
    environment: 'jsdom',
  },
})
