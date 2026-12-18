import React from 'react'
import { createRoot } from 'react-dom/client'
import { BrowserRouter } from 'react-router-dom'
import App from './App'
import { ErrorBoundary, reloadOnce } from './components/ErrorBoundary'
import './styles.css'

// a part of the app loaded on demand is gone from the server (it was updated since this tab opened): load the page
// again to get the new build (see ErrorBoundary)
window.addEventListener('vite:preloadError', () => { reloadOnce() })

createRoot(document.getElementById('root')!).render(
  <React.StrictMode>
    <ErrorBoundary>
      <BrowserRouter>
        <App />
      </BrowserRouter>
    </ErrorBoundary>
  </React.StrictMode>,
)
