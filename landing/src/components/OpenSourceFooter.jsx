import { GitFork, Github, Mail, MessageSquareWarning } from 'lucide-react';

const REPO_URL = 'https://github.com/Abhisheksinha1506/MeridianPOS';
const EMAIL = 'abhisheksinha1506@gmail.com';

export default function OpenSourceFooter() {
  return (
    <>
      <section id="contribute" className="scroll-mt-20 border-b border-slate-800/70 py-14 sm:py-20">
        <div className="mx-auto max-w-6xl px-4 sm:px-6">
          <div className="rounded-2xl border border-slate-800 bg-gradient-to-br from-surface-900 via-surface-900 to-emerald-950/20 p-5 sm:p-12">
            <div className="flex flex-col justify-between gap-8 lg:flex-row lg:items-center">
              <div className="max-w-2xl">
                <p className="font-mono text-xs font-semibold uppercase tracking-wider text-emerald-400">
                  Open Source
                </p>
                <h2 className="mt-2 text-2xl font-bold min-[400px]:text-3xl tracking-tight text-white">
                  Built in the open. Contributions welcome.
                </h2>
                <p className="mt-3 text-base text-slate-400">
                  Help expand hardware acquirer drivers behind <code className="font-mono text-slate-200">hal.py</code>,
                  add new country tax profiles, or improve the KVS/Till PWA. Fork the repository, open a pull request,
                  or report an issue on GitHub.
                </p>
              </div>

              <div className="flex shrink-0 flex-col gap-3 min-[400px]:flex-row min-[400px]:flex-wrap">
                <a
                  href={REPO_URL}
                  target="_blank"
                  rel="noreferrer"
                  className="inline-flex min-h-11 items-center justify-center gap-2 rounded-lg bg-emerald-500 px-4 py-2.5 text-sm font-semibold text-slate-950 transition hover:bg-emerald-400"
                >
                  <GitFork className="h-4 w-4" />
                  <span>Fork Repository</span>
                </a>
                <a
                  href={`${REPO_URL}/issues`}
                  target="_blank"
                  rel="noreferrer"
                  className="inline-flex min-h-11 items-center justify-center gap-2 rounded-lg border border-slate-700 bg-surface-850 px-4 py-2.5 text-sm font-semibold text-slate-200 transition hover:border-slate-600 hover:bg-surface-800"
                >
                  <MessageSquareWarning className="h-4 w-4 text-amber-400" />
                  <span>Report an Issue</span>
                </a>
              </div>
            </div>
          </div>
        </div>
      </section>

      <footer id="contact" className="scroll-mt-20 bg-surface-950 py-10 sm:py-12">
        <div className="mx-auto flex max-w-6xl flex-col justify-between gap-8 px-4 sm:px-6 md:flex-row md:items-center">
          <div>
            <div className="flex items-center gap-2.5">
              <span className="text-base font-bold text-white">MeridianPOS</span>
              <span className="rounded border border-slate-800 bg-surface-900 px-2 py-0.5 font-mono text-[11px] text-slate-400">
                MIT License
              </span>
            </div>
            <p className="mt-2 text-sm text-slate-400">
              &copy; {new Date().getFullYear()} MeridianPOS Contributors. All rights reserved.
            </p>
          </div>

          <div className="flex flex-col items-start gap-x-6 gap-y-1 text-sm sm:flex-row sm:flex-wrap sm:items-center">
            <a
              href={`mailto:${EMAIL}`}
              className="inline-flex min-h-11 items-center gap-2 text-slate-300 transition hover:text-emerald-400"
            >
              <Mail className="h-4 w-4 text-emerald-400" />
              <span>{EMAIL}</span>
            </a>
            <a
              href={REPO_URL}
              target="_blank"
              rel="noreferrer"
              className="inline-flex min-h-11 items-center gap-2 text-slate-300 transition hover:text-white"
            >
              <Github className="h-4 w-4" />
              <span>GitHub</span>
            </a>
            <a
              href="https://vercel.com"
              target="_blank"
              rel="noreferrer"
              className="inline-flex min-h-11 items-center gap-1.5 rounded-md border border-slate-800 bg-surface-900 px-2.5 py-1 font-mono text-xs text-slate-300 transition hover:border-slate-700"
            >
              <span className="text-white">&#9650;</span>
              <span>Deployed on Vercel</span>
            </a>
          </div>
        </div>
      </footer>
    </>
  );
}
