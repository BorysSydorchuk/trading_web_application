import { useCallback, useState } from 'react'

/** Unit of the P&L-type hero charts: sum of the trades' % or sum of their R (owner 2026-12-03). */
export const HERO_UNITS = ['pct', 'r'] as const
export type HeroUnit = (typeof HERO_UNITS)[number]

const STORAGE_KEY = 'tj.home.heroUnit'
const DEFAULT_UNIT: HeroUnit = 'pct'

/** The unit remembered in this browser; storage may be unavailable (private mode): «%» then. */
export function loadHeroUnit(): HeroUnit {
  try {
    return window.localStorage.getItem(STORAGE_KEY) === 'r' ? 'r' : DEFAULT_UNIT
  } catch {
    return DEFAULT_UNIT
  }
}

export function saveHeroUnit(unit: HeroUnit): void {
  try {
    window.localStorage.setItem(STORAGE_KEY, unit)
  } catch {
    // Storage unavailable: the choice lasts until reload.
  }
}

export function useHeroUnit(): [HeroUnit, (unit: HeroUnit) => void] {
  const [unit, setUnit] = useState<HeroUnit>(loadHeroUnit)
  const choose = useCallback((next: HeroUnit) => {
    setUnit(next)
    saveHeroUnit(next)
  }, [])
  return [unit, choose]
}
