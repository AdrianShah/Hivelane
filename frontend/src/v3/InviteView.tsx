import type { ReactNode } from 'react';
import { PageHead } from './Views';

/** The invite page (?view=invite); `children` is the InviteContent the sheet shows too. */
export default function InviteView({ children }: { children: ReactNode }) {
  return (
    <div className="v3-grid v3-grid--single">
      <div className="v3-main">
        <PageHead
          title="Bring your team into this room."
          sub="Each teammate joins once from their repo; their agent then shows up as a lane."
        />
        <section className="v3-section" style={{ maxWidth: 720 }}>
          {children}
        </section>
      </div>
    </div>
  );
}
