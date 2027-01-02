import type { ReactNode } from 'react';

/** A view's opening: a sentence, a line under it, and optional actions. */
export default function PageHead({ title, sub, children }: { title: ReactNode; sub?: ReactNode; children?: ReactNode }) {
  return (
    <section className="v3-section" style={{ paddingTop: 30 }}>
      <h1 className="v3-headline">{title}</h1>
      {sub ? <p className="v3-sub">{sub}</p> : null}
      {children ? (
        <div className="v3-actions" style={{ marginTop: 16 }}>
          {children}
        </div>
      ) : null}
    </section>
  );
}
