import { useEffect, useRef, type ReactNode } from "react";

export type ReaderEdge = "rail" | "cast";
export type OpenEdge = { side: ReaderEdge; trigger?: HTMLElement } | null;

type Props = {
  side: ReaderEdge;
  active: OpenEdge;
  onChange: (edge: OpenEdge) => void;
  children: ReactNode;
};

export function ReaderEdgePanel({ side, active, onChange, children }: Props) {
  const panel = useRef<HTMLDivElement>(null);
  const open = active?.side === side;
  const trigger = open ? active.trigger : undefined;

  useEffect(() => {
    if (!open) return;
    if (trigger) panel.current?.focus({ preventScroll: true });
    const outside = (event: Event) => {
      if (event.target instanceof Node && !panel.current?.contains(event.target) && !trigger?.contains(event.target)) onChange(null);
    };
    const escape = (event: KeyboardEvent) => {
      if (event.key !== "Escape" || event.defaultPrevented) return;
      if (panel.current?.contains(document.activeElement)) trigger?.focus({ preventScroll: true });
      onChange(null);
    };
    document.addEventListener("pointerdown", outside);
    document.addEventListener("focusin", outside);
    document.addEventListener("keydown", escape);
    return () => {
      document.removeEventListener("pointerdown", outside);
      document.removeEventListener("focusin", outside);
      document.removeEventListener("keydown", escape);
    };
  }, [open, trigger, onChange]);

  return (
    <div
      ref={panel}
      className={`v2r-edge v2r-edge--${side}${open ? " is-open" : ""}`}
      tabIndex={open ? -1 : undefined}
      onPointerEnter={(event) => {
        if (!open && event.pointerType === "mouse") onChange({ side });
      }}
      onPointerLeave={(event) => {
        if (open && event.pointerType === "mouse" && !panel.current?.querySelector(":focus-visible")) onChange(null);
      }}
    >
      {open && children}
    </div>
  );
}
