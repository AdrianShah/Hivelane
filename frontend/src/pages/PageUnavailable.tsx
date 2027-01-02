import SiteLayout from '../site/SiteLayout';

/** Shown when a page's code could not be downloaded, even after a reload. */
export default function PageUnavailable() {
  return (
    <SiteLayout title="Page not loaded" minimal>
      <div className="v3-start">
        <h1 className="v3-headline v3-start__title">This page did not load.</h1>
        <p className="v3-sub v3-start__sub">
          Part of it could not be downloaded. Check your connection, then try again.
        </p>
        <div className="v3-start__actions">
          <button type="button" className="v3-btn v3-btn--primary v3-btn--pill" onClick={() => window.location.reload()}>
            Reload
          </button>
        </div>
      </div>
    </SiteLayout>
  );
}
