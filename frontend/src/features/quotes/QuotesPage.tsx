import { useEffect } from "react";
import { Link } from "react-router-dom";
import { keepPreviousData, useQuery } from "@tanstack/react-query";
import { FilePlus2 } from "lucide-react";
import { api } from "../../lib/api";
import { useListParams } from "../../lib/useListParams";
import { Badge, buttonClass, Card, Select } from "../../components/ui";
import { useAuthStore } from "../../stores/authStore";
import type {
  Envelope,
  Meta,
  PolicyType,
  QuoteListItem,
  QuoteStatus,
} from "../../types";
import { formatMoney } from "../../types";

const PER_PAGE = 10;

const STATUSES: QuoteStatus[] = [
  "draft",
  "pending_review",
  "approved",
  "rejected",
  "bound",
  "expired",
];
const TYPES: PolicyType[] = ["auto", "home", "life"];

export function QuotesPage() {
  const role = useAuthStore((s) => s.user?.role);
  const canCreate = role === "customer" || role === "agent" || role === "super_admin";
  const { page, setPage, filter, setFilter } = useListParams();
  const status = filter("status", STATUSES);
  const policyType = filter("policyType", TYPES);

  const { data, isLoading, isError, isPlaceholderData } = useQuery({
    queryKey: ["quotes", { page, status, policyType }],
    placeholderData: keepPreviousData,
    queryFn: async () => {
      const res = await api.get<Envelope<QuoteListItem[]>>("/quotes", {
        params: {
          page,
          per_page: PER_PAGE,
          status: status || undefined,
          policy_type: policyType || undefined,
        },
      });
      return { items: res.data.data ?? [], meta: res.data.meta ?? (null as Meta | null) };
    },
  });

  const total = data?.meta?.total ?? 0;
  const totalPages = Math.max(1, Math.ceil(total / PER_PAGE));
  const pastEnd = Boolean(data?.meta) && !isPlaceholderData && page > totalPages;
  // Rows can leave a filter (or a link can be old), taking the last page along.
  useEffect(() => {
    if (pastEnd) setPage(totalPages);
  });

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <h2 className="text-2xl font-bold text-slate-800">Quotes</h2>
        {canCreate && (
          <Link to="/quotes/new" className={buttonClass()}>
            <FilePlus2 className="h-4 w-4" />
            New quote
          </Link>
        )}
      </div>

      <div className="flex flex-wrap gap-3">
        <Select
          aria-label="Filter by status"
          value={status}
          onChange={(e) => setFilter("status", e.target.value)}
          className="w-48"
        >
          <option value="">All statuses</option>
          {STATUSES.map((s) => (
            <option key={s} value={s}>
              {s.replace(/_/g, " ")}
            </option>
          ))}
        </Select>
        <Select
          aria-label="Filter by type"
          value={policyType}
          onChange={(e) => setFilter("policyType", e.target.value)}
          className="w-40"
        >
          <option value="">All types</option>
          <option value="auto">Auto</option>
          <option value="home">Home</option>
          <option value="life">Life</option>
        </Select>
      </div>

      <Card className="overflow-x-auto p-0">
        <table className="w-full text-left text-sm">
          <thead className="border-b border-slate-200 bg-slate-50 text-xs uppercase tracking-wide text-slate-500">
            <tr>
              <th className="px-6 py-3">Type</th>
              <th className="px-6 py-3">Status</th>
              <th className="px-6 py-3">Premium</th>
              <th className="px-6 py-3">Risk</th>
              <th className="px-6 py-3">Effective</th>
              <th className="px-6 py-3" />
            </tr>
          </thead>
          <tbody>
            {isLoading && (
              <tr>
                <td colSpan={6} className="px-6 py-8 text-center text-slate-500">
                  Loading quotes…
                </td>
              </tr>
            )}
            {isError && (
              <tr>
                <td colSpan={6} className="px-6 py-8 text-center text-red-600">
                  Failed to load quotes.
                </td>
              </tr>
            )}
            {data && data.items.length === 0 && !isLoading && (
              <tr>
                <td colSpan={6} className="px-6 py-8 text-center text-slate-500">
                  No quotes found.
                </td>
              </tr>
            )}
            {data?.items.map((q) => (
              <tr key={q.id} className="border-b border-slate-100 last:border-0">
                <td className="px-6 py-3 capitalize text-slate-800">{q.policy_type}</td>
                <td className="px-6 py-3">
                  <Badge value={q.status} />
                </td>
                <td className="px-6 py-3 text-slate-700">
                  {formatMoney(q.quoted_premium)}
                </td>
                <td className="px-6 py-3">
                  <Badge value={q.risk_tier} />
                </td>
                <td className="whitespace-nowrap px-6 py-3 text-slate-600">
                  {q.effective_date ?? "—"}
                </td>
                <td className="px-6 py-3 text-right">
                  <Link
                    to={`/quotes/${q.id}`}
                    aria-label={`View ${q.policy_type} quote ${q.id.slice(0, 8)}`}
                    className="text-indigo-600 hover:underline"
                  >
                    View
                  </Link>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </Card>

      <div className="flex items-center justify-between text-sm text-slate-500">
        <span>{total} total quotes</span>
        <div className="flex items-center gap-2">
          <button
            onClick={() => setPage(page - 1)}
            disabled={page <= 1}
            className="rounded-lg border border-slate-300 px-3 py-1 disabled:opacity-50"
          >
            Previous
          </button>
          <span>
            Page {page} of {totalPages}
          </span>
          <button
            onClick={() => setPage(page + 1)}
            disabled={page >= totalPages}
            className="rounded-lg border border-slate-300 px-3 py-1 disabled:opacity-50"
          >
            Next
          </button>
        </div>
      </div>
    </div>
  );
}
