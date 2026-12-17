import { useEffect, useRef, type ReactNode } from "react";

export type OpenEdge = { trigger?: HTMLElement } | null;

type Props = {
  active: OpenEdge;
  onChange: (edge: OpenEdge) => void;
  children: ReactNode;
};

export function ReaderEdgePanel({ active, onChange, children }: Props) {
  const panel = useRef<HTMLDivElement>(null);
  const open = active !== null;
  const trigger = active?.trigger;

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
      className={`v2r-edge v2r-edge--cast${open ? " is-open" : ""}`}
      tabIndex={open ? -1 : undefined}
      onPointerEnter={(event) => {
        if (!open && event.pointerType === "mouse") onChange({});
      }}
      onPointerLeave={(event) => {
        if (open && event.pointerType === "mouse" && !panel.current?.querySelector(":focus-visible")) onChange(null);
      }}
    >
      {open && children}
    </div>
  );
}
