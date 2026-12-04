import { StrictMode, useEffect, useState, type ComponentType } from 'react'
import { createRoot } from 'react-dom/client'
import type { Theme } from './kit'
import HeroChat from './illustrations/HeroChat'
import { Asks, Coordination, Crown, Delegation, Owner, Trust } from './illustrations/Bento'
import Matrix from './illustrations/Matrix'
import Console from './illustrations/Console'

// The page is plain HTML (index.html): it reads fully without JS. This file
// only mounts the illustrations into their empty slots (the page hides them
// without JS). Reduced motion shows each Stage's poster frame.

const dark = window.matchMedia('(prefers-color-scheme: dark)')

function useTheme(): Theme {
  const [theme, setTheme] = useState<Theme>(dark.matches ? 'dark' : 'light')
  useEffect(() => {
    const on = () => setTheme(dark.matches ? 'dark' : 'light')
    dark.addEventListener('change', on)
    return () => dark.removeEventListener('change', on)
  }, [])
  return theme
}

function Hero() {
  const theme = useTheme()
  const [run, setRun] = useState(0)
  return (
    <>
      <div className="hero-stage">
        <HeroChat key={run} theme={theme} />
      </div>
      <p className="hero-caption">
        <span>A typical exchange in Mattermost, as the bridge shows it. Names are examples.</span>
        <button type="button" className="replay" onClick={() => setRun((n) => n + 1)}>
          Replay
        </button>
      </p>
    </>
  )
}

function Themed({ of: Picture }: { of: ComponentType<{ theme: Theme }> }) {
  return <Picture theme={useTheme()} />
}

const PICTURES: Record<string, ComponentType<{ theme: Theme }>> = {
  coordination: Coordination,
  asks: Asks,
  crown: Crown,
  owner: Owner,
  trust: Trust,
  delegation: Delegation,
  matrix: Matrix,
  console: Console,
}

const hero = document.getElementById('hero-demo')
if (hero) {
  createRoot(hero).render(
    <StrictMode>
      <Hero />
    </StrictMode>,
  )
}

document.querySelectorAll<HTMLElement>('[data-picture]').forEach((slot) => {
  const Picture = PICTURES[slot.dataset.picture ?? '']
  if (!Picture) return
  createRoot(slot).render(
    <StrictMode>
      <Themed of={Picture} />
    </StrictMode>,
  )
})
