import { useEffect, useRef, useState } from "react";
import { Link } from "react-router-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Bell } from "lucide-react";
import { api } from "../../lib/api";
import type { AppNotification, Envelope } from "../../types";

export function NotificationBell() {
  const qc = useQueryClient();
  const [open, setOpen] = useState(false);
  const panelRef = useRef<HTMLDivElement>(null);
  const bellRef = useRef<HTMLButtonElement>(null);

  const { data: unread = 0 } = useQuery({
    queryKey: ["notifications", "unread-count"],
    queryFn: async () => {
      const res = await api.get<Envelope<{ unread: number }>>(
        "/notifications/unread-count",
      );
      return res.data.data?.unread ?? 0;
    },
    refetchInterval: 30_000,
  });

  const { data: recent = [], isPending, isError } = useQuery({
    queryKey: ["notifications", "recent"],
    enabled: open,
    queryFn: async () => {
      const res = await api.get<Envelope<AppNotification[]>>("/notifications", {
        params: { per_page: 10 },
      });
      return res.data.data ?? [];
    },
  });

  const markRead = useMutation({
    mutationFn: async (id: string) => {
      await api.post(`/notifications/${id}/read`);
    },
    onSuccess: async () => {
      await qc.invalidateQueries({ queryKey: ["notifications"] });
      // The customer dashboard shows the unread count too.
      qc.invalidateQueries({ queryKey: ["reports", "customer"] });
    },
  });

  useEffect(() => {
    if (!open) return;
    function onClick(event: MouseEvent) {
      if (
        panelRef.current &&
        !panelRef.current.contains(event.target as Node)
      ) {
        setOpen(false);
      }
    }
    function onKey(event: KeyboardEvent) {
      if (event.key !== "Escape") return;
      setOpen(false);
      bellRef.current?.focus();
    }
    document.addEventListener("mousedown", onClick);
    document.addEventListener("keydown", onKey);
    return () => {
      document.removeEventListener("mousedown", onClick);
      document.removeEventListener("keydown", onKey);
    };
  }, [open]);

  const count = unread > 99 ? "99+" : String(unread);

  return (
    <div className="relative" ref={panelRef}>
      <button
        ref={bellRef}
        type="button"
        aria-expanded={open}
        onClick={() => setOpen((v) => !v)}
        className="relative rounded-lg p-2 text-slate-600 hover:bg-slate-100"
        aria-label={unread > 0 ? `Notifications, ${count} unread` : "Notifications"}
      >
        <Bell className="h-5 w-5" />
        {unread > 0 && (
          <span className="absolute -right-0.5 -top-0.5 flex h-4 min-w-4 items-center justify-center rounded-full bg-red-600 px-1 text-[10px] font-semibold text-white">
            {count}
          </span>
        )}
      </button>

      {open && (
        <div className="fixed inset-x-4 z-20 mt-2 sm:absolute sm:inset-x-auto sm:right-0 sm:w-80 rounded-lg border border-slate-200 bg-white shadow-lg">
          <div className="flex items-center justify-between border-b border-slate-100 px-3 py-2">
            <p className="text-sm font-semibold text-slate-800">Notifications</p>
            <Link
              to="/notifications"
              onClick={() => setOpen(false)}
              className="text-xs font-medium text-indigo-600 hover:text-indigo-700"
            >
              View all
            </Link>
          </div>
          <ul className="max-h-80 overflow-y-auto">
            {isError && (
              <li role="alert" className="px-3 py-6 text-center text-sm text-red-600">
                Failed to load notifications.
              </li>
            )}
            {isPending && (
              <li className="px-3 py-6 text-center text-sm text-slate-500">
                Loading notifications...
              </li>
            )}
            {!isPending && !isError && recent.length === 0 && (
              <li className="px-3 py-6 text-center text-sm text-slate-500">
                No notifications yet.
              </li>
            )}
            {recent.map((n) => (
              <li key={n.id} className="border-b border-slate-50 last:border-0">
                <button
                  type="button"
                  aria-disabled={!n.is_read && markRead.isPending && markRead.variables === n.id}
                  className={`w-full px-3 py-2.5 text-left hover:bg-slate-50 ${
                    n.is_read ? "" : "bg-indigo-50/40"
                  }`}
                  onClick={() => {
                    const marking = markRead.isPending && markRead.variables === n.id;
                    if (!n.is_read && !marking) markRead.mutate(n.id);
                  }}
                >
                  <p className="text-sm font-medium text-slate-800">
                    {n.title ?? "Notification"}
                  </p>
                  <p className="mt-0.5 line-clamp-2 text-xs text-slate-600">
                    {n.body}
                  </p>
                  <p className="mt-1 text-[11px] text-slate-500">
                    {new Date(n.created_at).toLocaleString()}
                  </p>
                </button>
                {markRead.isError && markRead.variables === n.id && !n.is_read && (
                  <p role="alert" className="px-3 pb-2 text-sm text-red-600">
                    Could not mark as read. Try again.
                  </p>
                )}
              </li>
            ))}
          </ul>
        </div>
      )}
    </div>
  );
}
