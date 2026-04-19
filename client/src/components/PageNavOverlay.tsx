"use client";

import { useEffect, useState } from "react";
import { usePathname } from "next/navigation";


/**
 * Layout-level cross-fade overlay. Lives in `app/layout.tsx` so it
 * survives soft (router.push) navigations between `/` and `/exterior`
 * — the inline page-cover-out animation only ran on full reload
 * because soft navigation doesn't remount the page wrapper before the
 * canvas + HUDs settle.
 *
 * On every pathname change:
 *   1. Snap to opaque black instantly (no transition while opacity=1)
 *   2. Hold black for HOLD_MS so the destination page's canvas + HUDs
 *      have time to mount + first-paint
 *   3. Fade to transparent over FADE_MS
 *
 * `pointer-events-none` lets the user click through during the fade.
 */

const HOLD_MS = 600;
const FADE_MS = 500;

export default function PageNavOverlay() {
  const pathname = usePathname();
  const [opacity, setOpacity] = useState(0);
  const [transitioning, setTransitioning] = useState(false);

  useEffect(() => {
    // Snap to opaque + skip transition so the cover appears instantly.
    setTransitioning(false);
    setOpacity(1);
    const fadeAt = window.setTimeout(() => {
      // Begin the fade on the next frame.
      setTransitioning(true);
      setOpacity(0);
    }, HOLD_MS);
    return () => window.clearTimeout(fadeAt);
  }, [pathname]);

  return (
    <div
      aria-hidden
      className="fixed inset-0 z-[100] bg-black pointer-events-none"
      style={{
        opacity,
        transition: transitioning ? `opacity ${FADE_MS}ms ease-out` : "none",
      }}
    />
  );
}
