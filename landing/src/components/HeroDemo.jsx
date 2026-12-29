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
    <section className="terminal-grid relative overflow-hidden border-b border-slate-800/70 pb-20 pt-14 sm:pt-20">
      <div className="mx-auto max-w-6xl px-4 sm:px-6">
        <div className="mx-auto max-w-3xl text-center">
          <div className="mb-5 inline-flex items-center gap-2 rounded-full border border-emerald-500/30 bg-emerald-500/10 px-3.5 py-1 text-xs font-medium text-emerald-300">
            <span className="h-1.5 w-1.5 rounded-full bg-emerald-400" />
            Offline-First · Zero Licensing Fees · Linux, Windows &amp; Android
          </div>

          <h1 className="text-4xl font-extrabold tracking-tight text-white sm:text-5xl lg:text-6xl">
            Point of Sale that never stops when the internet drops.
          </h1>

          <p className="mt-5 text-base leading-relaxed text-slate-400 sm:text-lg">
            MeridianPOS is an open-source, crash-safe POS, Kitchen Display (<code className="font-mono text-slate-200">KVS</code>), and
            store operations platform built for quick-service restaurants, cafes, and retail counters—powered by local
            SQLite WAL and zero external runtime dependencies.
          </p>

          {/* Quick-copy install bar */}
          <div className="mx-auto mt-8 flex max-w-2xl items-center justify-between gap-2 rounded-xl border border-slate-800 bg-surface-900/95 p-2 pl-4 shadow-lg shadow-black/40">
            <code className="truncate font-mono text-xs text-slate-300 sm:text-sm">
              <span className="select-none text-emerald-400">$ </span>
              {INSTALL_CMD}
            </code>
            <button
              type="button"
              onClick={handleCopy}
              aria-label="Copy installation command"
              className="inline-flex shrink-0 items-center gap-1.5 rounded-lg border border-slate-700/80 bg-surface-850 px-3 py-1.5 text-xs font-medium text-slate-200 transition hover:border-emerald-500/40 hover:text-white"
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
          <div className="mt-7 flex flex-wrap items-center justify-center gap-3.5">
            <a
              href="#quickstart"
              className="inline-flex items-center gap-2 rounded-lg bg-emerald-500 px-5 py-2.5 text-sm font-semibold text-slate-950 shadow-sm shadow-emerald-500/20 transition hover:bg-emerald-400"
            >
              <span>Get Started</span>
              <ArrowRight className="h-4 w-4" />
            </a>
            <a
              href={REPO_URL}
              target="_blank"
              rel="noreferrer"
              className="inline-flex items-center gap-2 rounded-lg border border-slate-700/80 bg-surface-900 px-5 py-2.5 text-sm font-semibold text-slate-200 transition hover:border-slate-600 hover:bg-surface-850"
            >
              <Star className="h-4 w-4 text-amber-400" />
              <span>Star on GitHub</span>
            </a>
          </div>
        </div>

        {/* Visual Demo Frame */}
        <div id="demo" className="mx-auto mt-14 max-w-5xl scroll-mt-24">
          <div className="overflow-hidden rounded-2xl border border-slate-800 bg-surface-900 shadow-2xl shadow-black/60">
            {/* Browser/Terminal Chrome */}
            <div className="flex flex-wrap items-center justify-between gap-3 border-b border-slate-800 bg-surface-850 px-4 py-3">
              <div className="flex items-center gap-2">
                <span className="h-3 w-3 rounded-full bg-rose-500/80" />
                <span className="h-3 w-3 rounded-full bg-amber-400/80" />
                <span className="h-3 w-3 rounded-full bg-emerald-500/80" />
                <span className="ml-2 font-mono text-xs text-slate-400">
                  meridian-pos — waystation &amp; register workflow
                </span>
              </div>

              <div className="flex items-center gap-1 rounded-lg border border-slate-800 bg-surface-950 p-0.5 text-xs">
                <button
                  type="button"
                  onClick={() => setView('gif')}
                  className={`inline-flex items-center gap-1.5 rounded-md px-2.5 py-1 font-medium transition ${
                    view === 'gif' ? 'bg-surface-800 text-emerald-300' : 'text-slate-400 hover:text-slate-200'
                  }`}
                >
                  <Play className="h-3 w-3" />
                  <span>Workflow GIF</span>
                </button>
                <button
                  type="button"
                  onClick={() => setView('ui')}
                  className={`rounded-md px-2.5 py-1 font-medium transition ${
                    view === 'ui' ? 'bg-surface-800 text-emerald-300' : 'text-slate-400 hover:text-slate-200'
                  }`}
                >
                  Till &amp; KVS UI
                </button>
              </div>
            </div>

            {/* Aspect-locked container prevents Cumulative Layout Shift */}
            <div className="relative aspect-video w-full bg-surface-950">
              {view === 'gif' ? (
                <img
                  src="/demo.gif"
                  alt="Animated demonstration of MeridianPOS opening a shift, adding QSR items, applying split card and cash tenders, committing an atomic SQLite invoice, and routing the ticket to the Kitchen Display System."
                  className="h-full w-full object-contain"
                />
              ) : (
                <img
                  src="/meridian-ui-preview.png"
                  alt="MeridianPOS dark-mode split-screen interface showing the counter checkout till with GST calculation on the left and the Kitchen Display System order board on the right."
                  className="h-full w-full object-cover"
                />
              )}
            </div>

            <div className="flex flex-col justify-between gap-2 border-t border-slate-800 bg-surface-900/90 px-4 py-3 text-xs text-slate-400 sm:flex-row sm:items-center">
              <p>
                <strong className="font-semibold text-slate-200">Live workflow:</strong> Shift open → SKU/modifier cart
                pricing → Split tender (<code className="font-mono text-emerald-300">Card + Cash</code>) → Atomic
                SQLite WAL commit &amp; KVS ticket dispatch.
              </p>
              <a
                href={REPO_URL}
                target="_blank"
                rel="noreferrer"
                className="inline-flex shrink-0 items-center gap-1 font-medium text-emerald-400 hover:text-emerald-300"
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
