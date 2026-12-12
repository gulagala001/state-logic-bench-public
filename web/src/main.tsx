import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'
import App from './App'
import { ActiveResultsProvider } from './data/ActiveResultsProvider'
import './index.css'

createRoot(document.getElementById('root')!).render(
  <StrictMode>
    <ActiveResultsProvider><App /></ActiveResultsProvider>
  </StrictMode>,
)
