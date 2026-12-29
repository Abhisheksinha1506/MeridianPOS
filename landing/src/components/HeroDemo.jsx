import { useState } from 'react';
import { ArrowRight, Check, Copy, Github, Play, Star } from 'lucide-react';

const REPO_URL = 'https://github.com/Abhisheksinha1506/MeridianPOS';
const INSTALL_CMD = 'git clone https://github.com/Abhisheksinha1506/MeridianPOS.git && cd MeridianPOS && pip install -e .';

export default function HeroDemo() {
  const [copied, setCopied] = useState(false);
  const [view, setView] = useState('gif');

  const handleCopy = async () => {
    try {
      await navigator.clipboard.writeText(INSTALL_CMD);
      setCopied(true);
      setTimeout(() => setCopied(false), 2000);
    } catch {
      setCopied(false);
    }
  };

  return (
    <section className="terminal-grid relative overflow-hidden border-b border-slate-800/70 pb-14 pt-10 sm:pb-20 sm:pt-20">
      <div className="mx-auto max-w-6xl px-4 sm:px-6">
        <div className="mx-auto max-w-3xl text-center">
          <div className="mb-5 inline-flex items-center gap-2 rounded-2xl border border-emerald-500/30 bg-emerald-500/10 px-3.5 py-1 text-xs font-medium text-emerald-300">
            <span className="h-1.5 w-1.5 shrink-0 rounded-full bg-emerald-400" />
            Offline-First · Zero Licensing Fees · Linux, Windows &amp; Android
          </div>

          <h1 className="text-balance text-3xl font-extrabold tracking-tight text-white min-[400px]:text-4xl sm:text-5xl lg:text-6xl">
            Point of Sale that never stops when the internet drops.
          </h1>

          <p className="mt-5 text-base leading-relaxed text-slate-400 sm:text-lg">
            MeridianPOS is an open-source, crash-safe POS, Kitchen Display (<code className="font-mono text-slate-200">KVS</code>), and
            store operations platform built for quick-service restaurants, cafes, and retail counters—powered by local
            SQLite WAL and zero external runtime dependencies.
          </p>

          {/* Quick-copy install bar */}
          <div className="mx-auto mt-8 flex max-w-2xl items-center justify-between gap-2 rounded-xl border border-slate-800 bg-surface-900/95 p-2 pl-4 shadow-lg shadow-black/40">
            <code className="min-w-0 truncate font-mono text-xs text-slate-300 sm:text-sm">
              <span className="select-none text-emerald-400">$ </span>
              {INSTALL_CMD}
            </code>
            <button
              type="button"
              onClick={handleCopy}
              aria-label="Copy installation command"
              className="inline-flex min-h-11 shrink-0 items-center gap-1.5 rounded-lg border border-slate-700/80 bg-surface-850 px-3 py-1.5 sm:min-h-9 text-xs font-medium text-slate-200 transition hover:border-emerald-500/40 hover:text-white"
            >
              {copied ? (
                <>
                  <Check className="h-3.5 w-3.5 text-emerald-400" />
                  <span>Copied</span>
                </>
              ) : (
                <>
                  <Copy className="h-3.5 w-3.5 text-slate-400" />
                  <span>Copy</span>
                </>
              )}
            </button>
          </div>

          {/* Primary & Secondary CTAs */}
          <div className="mt-7 flex flex-col items-stretch justify-center gap-3 min-[400px]:flex-row min-[400px]:items-center">
            <a
              href="#quickstart"
              className="inline-flex min-h-11 items-center justify-center gap-2 rounded-lg bg-emerald-500 px-5 py-2.5 text-sm font-semibold text-slate-950 shadow-sm shadow-emerald-500/20 transition hover:bg-emerald-400"
            >
              <span>Get Started</span>
              <ArrowRight className="h-4 w-4" />
            </a>
            <a
              href={REPO_URL}
              target="_blank"
              rel="noreferrer"
              className="inline-flex min-h-11 items-center justify-center gap-2 rounded-lg border border-slate-700/80 bg-surface-900 px-5 py-2.5 text-sm font-semibold text-slate-200 transition hover:border-slate-600 hover:bg-surface-850"
            >
              <Star className="h-4 w-4 text-amber-400" />
              <span>Star on GitHub</span>
            </a>
          </div>
        </div>

        {/* Visual Demo Frame */}
        <div id="demo" className="mx-auto mt-10 max-w-5xl scroll-mt-20 sm:mt-14">
          <div className="overflow-hidden rounded-2xl border border-slate-800 bg-surface-900 shadow-2xl shadow-black/60">
            {/* Browser/Terminal Chrome */}
            <div className="flex flex-wrap items-center justify-between gap-3 border-b border-slate-800 bg-surface-850 px-3 py-3 sm:px-4">
              <div className="hidden min-w-0 items-center gap-2 sm:flex">
                <span className="h-3 w-3 shrink-0 rounded-full bg-rose-500/80" />
                <span className="h-3 w-3 shrink-0 rounded-full bg-amber-400/80" />
                <span className="h-3 w-3 shrink-0 rounded-full bg-emerald-500/80" />
                <span className="ml-2 truncate font-mono text-xs text-slate-400">
                  meridian-pos — waystation &amp; register workflow
                </span>
              </div>

              <div className="flex w-full items-center gap-1 rounded-lg border border-slate-800 bg-surface-950 p-0.5 text-xs sm:w-auto">
                <button
                  type="button"
                  onClick={() => setView('gif')}
                  aria-pressed={view === 'gif'}
                  className={`inline-flex min-h-11 flex-1 items-center justify-center gap-1.5 rounded-md px-2.5 py-1 font-medium sm:min-h-8 sm:flex-none transition ${
                    view === 'gif' ? 'bg-surface-800 text-emerald-300' : 'text-slate-400 hover:text-slate-200'
                  }`}
                >
                  <Play className="h-3 w-3" />
                  <span>Workflow</span>
                </button>
                <button
                  type="button"
                  onClick={() => setView('ui')}
                  aria-pressed={view === 'ui'}
                  className={`min-h-11 flex-1 rounded-md px-2.5 py-1 font-medium sm:min-h-8 sm:flex-none transition ${
                    view === 'ui' ? 'bg-surface-800 text-emerald-300' : 'text-slate-400 hover:text-slate-200'
                  }`}
                >
                  Till &amp; KVS UI
                </button>
              </div>
            </div>

            {/* Aspect-locked container prevents Cumulative Layout Shift. Phones get a portrait recording. */}
            <div
              className="relative aspect-[39/70] w-full bg-surface-950 sm:aspect-video"
            >
              {view === 'gif' ? (
                <picture>
                  <source
                    media="(prefers-reduced-motion: reduce) and (max-width: 639px)"
                    srcSet="/workflow-mobile.png"
                  />
                  <source media="(prefers-reduced-motion: reduce)" srcSet="/workflow-desktop.png" />
                  <source media="(max-width: 639px)" srcSet="/workflow-mobile.gif" />
                  <img
                    src="/workflow-desktop.gif"
                    alt="Recording of the MeridianPOS web till: a cashier opens a shift, adds a burger with extra cheese, fries, and a cola, splits the bill between UPI and cash, enters the UPI reference after a QR payment, and gets a tax invoice. The kitchen screen then moves the order to ready, and it appears on the ready board."
                    className="h-full w-full object-contain"
                  />
                </picture>
              ) : (
                <picture>
                  <source media="(max-width: 639px)" srcSet="/till-and-kitchen-mobile.png" />
                  <img
                    src="/till-and-kitchen.png"
                    alt="Two MeridianPOS screens. The till shows an order of a burger, fries, and a cola with GST and the total. The kitchen screen shows three paid orders, one of them in preparation."
                    className="h-full w-full object-contain"
                  />
                </picture>
              )}
            </div>

            <div className="flex flex-col justify-between gap-2 border-t border-slate-800 bg-surface-900/90 px-4 py-3 text-xs text-slate-400 sm:flex-row sm:items-center">
              <p>
                <strong className="font-semibold text-slate-200">Recorded from the real app:</strong> Shift open → SKU/modifier cart
                pricing → Split tender (<code className="font-mono text-emerald-300">UPI + Cash</code>) → Atomic
                SQLite WAL commit &amp; KVS ticket dispatch.
              </p>
              <a
                href={REPO_URL}
                target="_blank"
                rel="noreferrer"
                className="inline-flex min-h-11 shrink-0 items-center gap-1 font-medium text-emerald-400 sm:min-h-0 hover:text-emerald-300"
              >
                <Github className="h-3.5 w-3.5" />
                <span>Inspect source</span>
              </a>
            </div>
          </div>
        </div>
      </div>
    </section>
  );
}
