import type { Config } from 'tailwindcss'

export default {
  content: ['./index.html', './src/**/*.{vue,js,ts,jsx,tsx}'],
  theme: {
    extend: {
      colors: {
        paper: {
          bg: '#eef3f1',
          card: '#ffffff',
          subtle: '#f7faf9',
          line: '#e2eae7',
        },
        ink: {
          DEFAULT: '#33424a',
          muted: '#8ba09b',
        },
        accent: {
          DEFAULT: '#4fb3a0',
          deep: '#2e8f7e',
          soft: '#e3f4f0',
        },
        amberish: {
          DEFAULT: '#d9a441',
          soft: '#faf0db',
        },
        slateblue: {
          DEFAULT: '#6b93b8',
          soft: '#e8f0f7',
        },
        softred: {
          DEFAULT: '#c96f6f',
          soft: '#f9e9e9',
        },
      },
      boxShadow: {
        card: '0 2px 10px rgba(51, 66, 74, 0.06)',
        popover: '0 8px 24px rgba(51, 66, 74, 0.10)',
      },
      fontFamily: {
        mono: [
          'JetBrains Mono',
          'Cascadia Code',
          'Consolas',
          'ui-monospace',
          'SFMono-Regular',
          'monospace',
        ],
        sans: [
          'Microsoft YaHei',
          'PingFang SC',
          'Inter',
          'system-ui',
          '-apple-system',
          'sans-serif',
        ],
      },
    },
  },
  plugins: [],
} satisfies Config
