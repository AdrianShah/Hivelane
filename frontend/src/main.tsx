import { StrictMode, Suspense } from 'react'
import { createRoot } from 'react-dom/client'
import { BrowserRouter, Navigate, Route, Routes } from 'react-router-dom'
import './index.css'
import './v3/v3.css'
import InviteJoin from './pages/InviteJoin.tsx'
import LegacyRoomRedirect from './pages/LegacyRoomRedirect.tsx'
import { lazyPage } from './pages/lazyPage.ts'
import Start from './pages/Start.tsx'
import About from './site/About.tsx'
import Landing from './site/Landing.tsx'
import { Privacy, Security, Terms } from './site/Legal.tsx'
import { basePath } from './relayUrl'

// Downloaded when opened: the dashboard is most of the code and nobody needs
// it to read the landing page or an invite; the updates only ever get longer.
// The other pages are a few kB each, less than a request for them is worth.
const RoomRoute = lazyPage('room', () => import('./pages/RoomRoute.tsx'))
const Updates = lazyPage('updates', () => import('./site/Updates.tsx'))

createRoot(document.getElementById('root')!).render(
  <StrictMode>
    <BrowserRouter basename={basePath() || '/'}>
      {/* Only a first visit straight to such a page shows the fallback: the
          router navigates in a transition, which keeps the page one comes from
          until the next is ready. Nothing on the body's themed background is
          what the tab showed while this script loaded, so nothing flashes. */}
      <Suspense fallback={null}>
        <Routes>
          <Route path="/" element={<Landing />} />
          <Route path="/start" element={<Start />} />
          <Route path="/about" element={<About />} />
          <Route path="/updates" element={<Updates />} />
          <Route path="/blog" element={<Navigate to="/updates?type=post" replace />} />
          <Route path="/changelog" element={<Navigate to="/updates?type=changelog" replace />} />
          <Route path="/privacy" element={<Privacy />} />
          <Route path="/terms" element={<Terms />} />
          <Route path="/security" element={<Security />} />
          <Route path="/r/:code" element={<RoomRoute />} />
          <Route path="/j/:code" element={<InviteJoin />} />
          <Route path="/room/:code" element={<LegacyRoomRedirect />} />
          <Route path="*" element={<Navigate to="/" replace />} />
        </Routes>
      </Suspense>
    </BrowserRouter>
  </StrictMode>,
)
