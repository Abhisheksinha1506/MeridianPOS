import { useState } from 'react';
import { Github, Menu, Terminal, X } from 'lucide-react';

const REPO_URL = 'https://github.com/Abhisheksinha1506/MeridianPOS';

const NAV_LINKS = [
  { label: 'Features', href: '#features' },
  { label: 'Demo', href: '#demo' },
  { label: 'Documentation', href: '#quickstart' },
  { label: 'Contact', href: '#contact' },
];

export default function Navbar() {
  const [open, setOpen] = useState(false);

  return (
    <header className="sticky top-0 z-50 border-b border-slate-800/80 bg-surface-950/85 backdrop-blur-md">
      <div className="mx-auto flex h-16 max-w-6xl items-center justify-between px-4 sm:px-6">
        <a href="#" className="flex items-center gap-2.5 text-slate-100">
          <span className="flex h-8 w-8 items-center justify-center rounded-lg border border-emerald-500/30 bg-emerald-500/10 text-emerald-400">
            <Terminal className="h-4 w-4" />
          </span>
          <span className="text-base font-bold tracking-tight">MeridianPOS</span>
          <span className="hidden rounded-full border border-slate-800 bg-surface-850 px-2 py-0.5 font-mono text-[11px] text-slate-400 sm:inline-block md:hidden lg:inline-block">
            v0.1.0
          </span>
        </a>

        <nav aria-label="Primary" className="hidden items-center gap-5 md:flex lg:gap-7">
          {NAV_LINKS.map((link) => (
            <a
              key={link.href}
              href={link.href}
              className="text-sm font-medium text-slate-400 transition-colors hover:text-slate-100"
            >
              {link.label}
            </a>
          ))}
        </nav>

        <div className="flex items-center gap-2 sm:gap-3">
          <a
            href={REPO_URL}
            target="_blank"
            rel="noreferrer"
            aria-label="View on GitHub"
            className="inline-flex items-center gap-2 min-h-11 rounded-lg border border-slate-700/80 bg-surface-850 px-3.5 py-2 text-sm font-medium text-slate-100 transition hover:border-emerald-500/50 hover:bg-surface-800"
          >
            <Github className="h-4 w-4 text-emerald-400" />
            <span className="hidden min-[360px]:inline sm:hidden">GitHub</span>
            <span className="hidden sm:inline">View on GitHub</span>
          </a>

          <button
            type="button"
            onClick={() => setOpen((v) => !v)}
            aria-label={open ? 'Close navigation menu' : 'Open navigation menu'}
            aria-expanded={open}
            className="inline-flex h-11 w-11 items-center justify-center rounded-lg border border-slate-800 text-slate-300 hover:bg-surface-850 md:hidden"
          >
            {open ? <X className="h-5 w-5" /> : <Menu className="h-5 w-5" />}
          </button>
        </div>
      </div>

      {open && (
        <nav aria-label="Mobile" className="border-t border-slate-800/80 bg-surface-900 px-4 py-3 md:hidden">
          <div className="flex flex-col gap-2">
            {NAV_LINKS.map((link) => (
              <a
                key={link.href}
                href={link.href}
                onClick={() => setOpen(false)}
                className="rounded-md px-3 py-3 text-sm font-medium text-slate-300 hover:bg-surface-850 hover:text-white"
              >
                {link.label}
              </a>
            ))}
          </div>
        </nav>
      )}
    </header>
  );
}
