import { useState } from 'react';
import { Check, Copy, Terminal } from 'lucide-react';

const SNIPPETS = {
  waystation: {
    label: 'WayStation Web Console',
    code: `# 1. Initialize admin, cashier & country tax profile (IN, US, GB, or EU)
python3 -m meridian_pos user-add --username boss --role admin
python3 -m meridian_pos user-add --username cash1 --role cashier --admin boss
python3 -m meridian_pos store-setup --admin boss

# 2. Import catalog & start the WayStation server (Till, KVS, ORB, Manager)
python3 -m meridian_pos catalog-import --file config/catalog_sample.json --admin boss
python3 -m meridian_pos waystation --host 127.0.0.1 --port 8080`,
  },
  register: {
    label: 'Interactive CLI Register',
    code: `# Start the keyboard-only cashier console
python3 -m meridian_pos register

login cash1
open-shift 50000 2026-12-29
add QSR-BGR-01 2
discount order 10% boss
pay card 10000 cash 50000
close-shift 60000`,
  },
};

export default function QuickStart() {
  const [tab, setTab] = useState('waystation');
  const [copied, setCopied] = useState(false);

  const active = SNIPPETS[tab];

  const copyCode = async () => {
    try {
      await navigator.clipboard.writeText(active.code);
      setCopied(true);
      setTimeout(() => setCopied(false), 2000);
    } catch {
      setCopied(false);
    }
  };

  return (
    <section id="quickstart" className="scroll-mt-20 border-b border-slate-800/70 py-14 sm:py-20">
      <div className="mx-auto max-w-6xl px-4 sm:px-6">
        <div className="grid grid-cols-1 items-start gap-8 lg:gap-10 lg:grid-cols-12">
          <div className="min-w-0 lg:col-span-5">
            <p className="font-mono text-xs font-semibold uppercase tracking-wider text-emerald-400">
              Quick Start
            </p>
            <h2 className="mt-2 text-2xl font-bold min-[400px]:text-3xl tracking-tight text-white">
              Up and ringing in under two minutes
            </h2>
            <p className="mt-3 text-sm leading-relaxed text-slate-400 sm:text-base">
              Run MeridianPOS locally with Python 3.11+ standard library—no Docker daemon or external database server
              required to test or deploy.
            </p>
            <ul className="mt-6 space-y-2.5 text-sm text-slate-300">
              <li className="flex items-center gap-2">
                <span className="h-1.5 w-1.5 shrink-0 rounded-full bg-emerald-400" />
                <span>Full unit test suite via <code className="font-mono text-slate-200">make test</code></span>
              </li>
              <li className="flex items-center gap-2">
                <span className="h-1.5 w-1.5 shrink-0 rounded-full bg-emerald-400" />
                <span>Idempotent installers for systemd, Windows &amp; Termux</span>
              </li>
              <li className="flex items-center gap-2">
                <span className="h-1.5 w-1.5 shrink-0 rounded-full bg-emerald-400" />
                <span>Mandatory TLS on any non-loopback WayStation bind</span>
              </li>
            </ul>
          </div>

          <div className="min-w-0 lg:col-span-7">
            <div className="overflow-hidden rounded-xl border border-slate-800 bg-surface-900 shadow-xl">
              <div className="flex flex-wrap items-center justify-between gap-2 border-b border-slate-800 bg-surface-850 px-3 py-2.5 sm:px-4">
                <div className="flex w-full items-center gap-1.5 sm:w-auto">
                  <Terminal className="mr-1.5 hidden h-4 w-4 text-emerald-400 sm:block" />
                  {Object.entries(SNIPPETS).map(([key, item]) => (
                    <button
                      key={key}
                      type="button"
                      onClick={() => setTab(key)}
                      aria-pressed={tab === key}
                      className={`min-h-11 flex-1 rounded-md px-2.5 py-1 text-xs sm:min-h-8 sm:flex-none font-medium transition ${
                        tab === key ? 'bg-surface-800 text-white' : 'text-slate-400 hover:text-slate-200'
                      }`}
                    >
                      {item.label}
                    </button>
                  ))}
                </div>

                <button
                  type="button"
                  onClick={copyCode}
                  className="inline-flex min-h-11 w-full items-center justify-center gap-1.5 rounded-md border border-slate-700/80 bg-surface-900 px-2.5 py-1 sm:min-h-8 sm:w-auto text-xs font-medium text-slate-300 hover:text-white"
                >
                  {copied ? (
                    <>
                      <Check className="h-3.5 w-3.5 text-emerald-400" />
                      <span>Copied</span>
                    </>
                  ) : (
                    <>
                      <Copy className="h-3.5 w-3.5" />
                      <span>Copy</span>
                    </>
                  )}
                </button>
              </div>

              <pre className="overflow-x-auto p-4 sm:p-5 font-mono text-xs leading-6 text-slate-200 sm:text-sm">
                <code>{active.code}</code>
              </pre>
            </div>
          </div>
        </div>
      </div>
    </section>
  );
}
