import { Card } from "@/components/ui/card";
import { Skeleton } from "@/components/ui/skeleton";
import { TableCell, TableRow } from "@/components/ui/table";
import { cn } from "@/lib/utils";

/** First-load placeholders shaped like the content. Later reloads keep the old figures, dimmed, instead.
 *  Skeleton pulses, and stops under reduced motion (motion-reduce:animate-none and the global rule). */

/** Says "Loading" to a screen reader once; the grey shapes themselves are hidden from it. */
export function Loading({ className, children }: { className?: string; children: React.ReactNode }) {
  return (
    <div aria-busy="true" className={className}>
      <span className="sr-only">Loading</span>
      <div aria-hidden="true" className="contents">{children}</div>
    </div>
  );
}

/** A row of stat cards: label, figure, caption. */
export function StatSkeletons({ count }: { count: number }) {
  return (
    <Loading className="grid grid-cols-[repeat(auto-fit,minmax(170px,1fr))] gap-3.5">
      {Array.from({ length: count }, (_, i) => (
        <Card key={i} className="gap-2.5 px-4.5">
          <Skeleton className="h-3 w-20" />
          <Skeleton className="h-7 w-24" />
          <Skeleton className="h-3 w-28" />
        </Card>
      ))}
    </Loading>
  );
}

/** A chart card: title, subtitle and the 220px plot. */
export function ChartSkeleton({ className }: { className?: string }) {
  return (
    <Card className={cn("px-4.5", className)}>
      <Skeleton className="h-4 w-44" />
      <Skeleton className="-mt-2 h-3 w-32" />
      <Skeleton className="h-[220px] w-full" />
    </Card>
  );
}

/** Table rows of grey bars, for a table whose header is already on screen. */
export function SkeletonRows({ rows, cols }: { rows: number; cols: number }) {
  return Array.from({ length: rows }, (_, r) => (
    <TableRow key={r} aria-hidden="true">
      {Array.from({ length: cols }, (_, c) => (
        <TableCell key={c}><Skeleton className={cn("h-4", c === 0 ? "w-40" : "w-16")} /></TableCell>
      ))}
    </TableRow>
  ));
}

/** A whole section card: title, caption and lines of a table. */
export function SectionSkeleton({ rows = 6, className }: { rows?: number; className?: string }) {
  return (
    <Card className={className}>
      <div className="flex flex-col gap-2 px-4.5">
        <Skeleton className="h-4 w-40" />
        <Skeleton className="h-3 w-64 max-w-full" />
      </div>
      <div className="flex flex-col border-t border-line">
        {Array.from({ length: rows }, (_, i) => (
          <div key={i} className="flex items-center gap-4 border-b border-line2 px-4.5 py-3 last:border-b-0">
            <Skeleton className="h-4 w-48 max-w-[40%]" />
            <Skeleton className="ml-auto h-4 w-16" />
            <Skeleton className="h-4 w-16" />
          </div>
        ))}
      </div>
    </Card>
  );
}
