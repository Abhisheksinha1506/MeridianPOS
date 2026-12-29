import Navbar from './components/Navbar.jsx';
import HeroDemo from './components/HeroDemo.jsx';
import Features from './components/Features.jsx';
import QuickStart from './components/QuickStart.jsx';
import OpenSourceFooter from './components/OpenSourceFooter.jsx';

export default function App() {
  return (
    <div className="min-h-screen bg-surface-950 text-slate-100">
      <Navbar />
      <main>
        <HeroDemo />
        <Features />
        <QuickStart />
      </main>
      <OpenSourceFooter />
    </div>
  );
}
