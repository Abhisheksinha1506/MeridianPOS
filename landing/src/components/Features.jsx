import { Database, Globe, MonitorCheck, ShieldCheck } from 'lucide-react';

const FEATURES = [
  {
    icon: Database,
    title: 'Crash-Safe Offline Billing',
    description:
      'Every sale, shift, stock deduction, and kitchen ticket commits locally in SQLite WAL mode. Queued IDC telemetry syncs automatically over TLS + HMAC when connectivity returns.',
  },
  {
    icon: Globe,
    title: 'Multi-Country Tax & Split Tenders',
    description:
      'Tax rules for IN (CGST+SGST or IGST, HSN, optional ₹1 rounding), US, GB, and EU. Split one bill across cash, UPI QR, card, and meal vouchers. Staff confirm non-cash payments by reference; no payment provider is connected.',
  },
  {
    icon: MonitorCheck,
    title: 'Integrated KVS & Order Ready Board',
    description:
      'Paid orders route straight to kitchen prep screens and customer pickup boards (queued → preparing → ready → served) on any browser or Android PWA kiosk.',
  },
  {
    icon: ShieldCheck,
    title: 'Anti-Theft & Hardware Ready',
    description:
      'Blind shift closes with variance tracking, supervisor approval for voids, returns, and cash taken out, raw ESC/POS 58mm/80mm thermal printers, RJ11 drawers, and Ed25519-signed updates.',
  },
];

export default function Features() {
  return (
    <section id="features" className="scroll-mt-20 border-b border-slate-800/70 py-14 sm:py-20">
      <div className="mx-auto max-w-6xl px-4 sm:px-6">
        <div className="max-w-2xl">
          <p className="font-mono text-xs font-semibold uppercase tracking-wider text-emerald-400">
            Core Capabilities
          </p>
          <h2 className="mt-2 text-2xl font-bold min-[400px]:text-3xl tracking-tight text-white sm:text-4xl">
            Engineered for peak-hour store reliability
          </h2>
          <p className="mt-3 text-base text-slate-400">
            No per-terminal SaaS fees, no cloud lock-in, and no fragile runtime dependencies.
          </p>
        </div>

        <div className="mt-8 grid gap-4 sm:mt-12 sm:gap-6 sm:grid-cols-2 lg:grid-cols-4">
          {FEATURES.map(({ icon: Icon, title, description }) => (
            <article
              key={title}
              className="group rounded-xl border border-slate-800/90 bg-surface-900/70 p-5 sm:p-6 transition hover:border-emerald-500/40 hover:bg-surface-900"
            >
              <div className="mb-4 inline-flex h-10 w-10 items-center justify-center rounded-lg border border-emerald-500/25 bg-emerald-500/10 text-emerald-400">
                <Icon className="h-5 w-5" />
              </div>
              <h3 className="text-base font-semibold text-white">{title}</h3>
              <p className="mt-2 text-sm leading-relaxed text-slate-400">{description}</p>
            </article>
          ))}
        </div>
      </div>
    </section>
  );
}
