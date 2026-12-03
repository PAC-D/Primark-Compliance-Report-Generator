"use client";

import { useEffect, useState } from "react";
import { toast } from "sonner";
import { startJob } from "@/components/JobStatus";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Skeleton } from "@/components/ui/skeleton";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { apiGet } from "@/lib/api";
import { int, message, stamp } from "@/lib/format";
import { monthName } from "@/lib/query";
import { Section } from "../dashboard/parts";

type Region = "BD" | "CN";
type Summary = { last_sent: string; sent: number; failed: number; unknown: number } | null;
type EmailStatus = { configured: boolean; regions: Record<Region, { enabled: boolean; summary: Summary }> };
type Preview = {
  to_send: { supplier: string; emails: string[]; last_error: string | null }[];
  skipped: { supplier: string; reason: string }[];
  already_sent: { supplier: string; emails: string[]; status: "sent" | "unknown"; sent_at: string }[];
};

const REGIONS: Region[] = ["BD", "CN"];
const NOT_SET_UP = "Email sending isn't set up yet.";
const plural = (n: number, word: string) => `${int(n)} ${word}${n === 1 ? "" : "s"}`;

function SendDialog({ month, region, busy, onClose }: { month: string; region: Region; busy: boolean; onClose: () => void }) {
  const [preview, setPreview] = useState<Preview | null>(null);
  const [problem, setProblem] = useState<string | null>(null);
  const [again, setAgain] = useState(false);
  const [to, setTo] = useState("");
  const [working, setWorking] = useState(false);
  const label = monthName(month);

  useEffect(() => {
    let live = true;
    apiGet<Preview>("/email/preview", { month, region }).then((p) => live && setPreview(p), (e) => live && setProblem(message(e)));
    return () => { live = false; };
  }, [month, region]);

  const toSend = preview?.to_send ?? [];
  const already = preview?.already_sent ?? [];
  const skipped = preview?.skipped ?? [];
  const n = toSend.length + (again ? already.filter((s) => s.emails.length > 0).length : 0); // the server skips those with no email
  const why = !preview ? null
    : toSend.length + skipped.length + already.length === 0 ? `No ${region} suppliers with lines in ${label}`
    : n > 0 ? null
    : skipped.length > 0 && already.length === 0 ? "None of them has an email address"
    : skipped.length > 0 ? "The rest were already sent or have no email address"
    : "All of them were already sent";

  const post = async (path: string, body: FormData) => {
    setWorking(true);
    const refused = await startJob(path, body);
    setWorking(false);
    if (refused) toast.error("Could not start", { description: refused });
    return refused === null;
  };
  const send = async () => {
    const body = new FormData();
    body.set("month", month);
    body.set("region", region);
    if (again) body.set("resend", "1");
    if (await post("/email/send", body)) onClose();
  };
  const test = async () => {
    const body = new FormData();
    body.set("month", month);
    body.set("region", region);
    body.set("to", to.trim());
    if (await post("/email/test", body)) toast.success("Test email started", { description: `Sending to ${to.trim()}` });
  };

  const heading = "text-xs font-medium text-ink2";
  return (
    <Dialog open onOpenChange={(o) => !o && onClose()}>
      <DialogContent>
        <DialogHeader>
          <DialogTitle>Send to {preview ? plural(n, `${region} supplier`) : `${region} suppliers`} for {label}?</DialogTitle>
          <DialogDescription>Each supplier gets its own PDF and Excel attached.</DialogDescription>
        </DialogHeader>
        {problem && <p className="text-danger" role="alert">{problem}</p>}
        {!preview && !problem && (
          <div aria-busy="true" className="flex flex-col gap-2">
            <span className="sr-only">Loading</span>
            {[92, 78, 85, 64].map((w, i) => <Skeleton key={i} aria-hidden="true" className="h-3" style={{ width: `${w}%` }} />)}
          </div>
        )}
        {preview && (
          <div role="region" className="flex max-h-[40vh] flex-col gap-3 overflow-auto text-sm" tabIndex={0} aria-label="Suppliers">
            {toSend.length > 0 && (
              <div className="flex flex-col gap-1">
                <h3 className={heading}>To send</h3>
                {toSend.map((s) => (
                  <p key={s.supplier}>{s.supplier} <span className="text-ink2">· {s.emails.join(", ")}</span>
                    {s.last_error && <span className="block text-xs text-danger">Failed last time: {s.last_error}</span>}
                  </p>
                ))}
              </div>
            )}
            {skipped.length > 0 && (
              <div className="flex flex-col gap-1">
                <h3 className={heading}>Skipped</h3>
                {skipped.map((s) => <p key={s.supplier}>{s.supplier} <span className="text-ink2">· {s.reason}</span></p>)}
              </div>
            )}
            {already.length > 0 && (
              <div className="flex flex-col gap-1">
                <h3 className={heading}>Already sent</h3>
                {already.map((s) => (
                  <p key={s.supplier}>{s.supplier} <span className="text-ink2">· {s.status === "unknown" ? "Unknown, " : ""}{stamp(s.sent_at)} · {s.emails.join(", ")}</span></p>
                ))}
              </div>
            )}
          </div>
        )}
        {preview && already.length > 0 && (
          <label className="flex items-center gap-2 text-sm">
            <Checkbox checked={again} onCheckedChange={(c) => setAgain(c === true)} /> Send again to already-sent suppliers
          </label>
        )}
        {why && <p className="text-ink2">{why}</p>}
        <div className="flex flex-col gap-1.5">
          <span className={heading}>Send a test</span>
          <div className="flex gap-2">
            <Input type="email" aria-label="Test address" placeholder="name@example.com" value={to} onChange={(e) => setTo(e.target.value)} />
            <Button variant="secondary" onClick={test} disabled={!to.trim() || busy || working}>Send test</Button>
          </div>
        </div>
        <DialogFooter>
          <Button variant="outline" onClick={onClose}>Cancel</Button>
          <Button onClick={send} disabled={!preview || n === 0 || busy || working}>
            {!again && (already.length > 0 || toSend.some((s) => s.last_error)) ?`Send to the ${int(n)} not yet sent` : `Send to ${plural(n, "supplier")}`}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

export function SupplierEmails({ month, busy, tick }: { month: string; busy: boolean; tick: number }) {
  const [status, setStatus] = useState<EmailStatus | null>(null);
  const [problem, setProblem] = useState<string | null>(null);
  const [open, setOpen] = useState<Region | null>(null);

  useEffect(() => {
    if (!month) return;
    let live = true;
    setStatus(null); // never act on the previous month's data while this one loads
    apiGet<EmailStatus>("/email/status", { month }).then(
      (s) => { if (live) { setStatus(s); setProblem(null); } },
      (e) => { if (live) { setStatus(null); setProblem(message(e)); } },
    );
    return () => { live = false; };
  }, [month, tick]);

  return (
    <>
      <Section title="Supplier emails" caption="Each supplier gets the monthly letter with its own PDF and Excel attached, from primark@pac-d.com.">
        <div className="border-t border-line">
          {problem && <p className="px-4.5 pt-3 text-danger" role="alert">{problem}</p>}
          {status && !status.configured && <p className="px-4.5 pt-3 text-ink2">{NOT_SET_UP}</p>}
          <Table>
            <TableHeader>
              <TableRow><TableHead>Region</TableHead><TableHead>Status</TableHead><TableHead><span className="sr-only">Actions</span></TableHead></TableRow>
            </TableHeader>
            <TableBody>
              {REGIONS.map((r) => {
                const it = status?.regions[r];
                const s = it?.summary;
                return (
                  <TableRow key={r}>
                    <TableCell>{r} suppliers</TableCell>
                    <TableCell>
                      {!it ? (problem ? <span className="text-ink2">Unknown</span>
                          : <><span className="sr-only">Loading</span><Skeleton aria-hidden="true" className="h-4 w-56 max-w-full" /></>)
                        : !it.enabled ? <span className="text-ink2">Coming later</span>
                        : !s ? <span className="text-ink2">Not sent for this month</span>
                        : <>Last sent {stamp(s.last_sent)} · {int(s.sent)} sent{s.failed > 0 && ` · ${int(s.failed)} failed`}{s.unknown > 0 && ` · ${int(s.unknown)} unknown`}</>}
                    </TableCell>
                    <TableCell className="text-right">
                      <Button variant="secondary" disabled={busy || !month || !status?.configured || !it?.enabled} title={status && !status.configured ? NOT_SET_UP : undefined} onClick={() => setOpen(r)}>
                        Send to {r} suppliers
                      </Button>
                    </TableCell>
                  </TableRow>
                );
              })}
            </TableBody>
          </Table>
        </div>
      </Section>
      {open && <SendDialog key={`${month}-${open}`} month={month} region={open} busy={busy} onClose={() => setOpen(null)} />}
    </>
  );
}
