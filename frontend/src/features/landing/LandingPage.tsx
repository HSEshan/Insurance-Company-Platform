import { useState } from "react";
import { Link, useNavigate } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import { ExternalLink, ShieldCheck } from "lucide-react";
import { api, apiDocsHref, getErrorMessage } from "../../lib/api";
import { useAuthStore } from "../../stores/authStore";
import { Alert, Button, buttonClass } from "../../components/ui";
import { ThemeToggle } from "../../components/ThemeToggle";
import { ChatWidget } from "../chat/ChatWidget";
import type { Envelope, LoginResult, PublicConfig, UserRole } from "../../types";

// One driver, rated by the real engine (backend/app/services/rating). The same
// case is pinned in backend/tests/test_rating_landing_example.py.
const EXAMPLE = {
  driver: "Driver aged 34, 2023 SUV, Colorado, full coverage",
  base: 900,
  factors: [
    ["SUV", 1.1],
    ["Vehicle from 2023", 1.1],
    ["One speeding ticket", 1.15],
    ["Credit score 760", 0.95],
    ["Home insured here too", 0.9],
  ] as [string, number][],
  annual: "$1,070.76",
  monthly: "$89.23",
};

// The four demo logins, in the order one policy passes through them.
const STEPS: Partial<Record<UserRole, { title: string; body: string }>> = {
  agent: {
    title: "Write a quote",
    body: "Pick a customer, price auto, home or life cover, and send it for review.",
  },
  manager: {
    title: "Approve and bind it",
    body: "Check the price factor by factor. Binding creates the policy, its payment schedule and its PDF.",
  },
  customer: {
    title: "File a claim",
    body: "See the policy, its bills and its documents, then report damage and attach a photo.",
  },
  adjuster: {
    title: "Decide the claim",
    body: "Investigate, ask for more information, then approve or reject. The customer can dispute a rejection.",
  },
};
const ORDER = Object.keys(STEPS);

const DETAILS = [
  [
    "A double click counts once",
    "A repeated submit is recognised in the database, and payments, binding and claim decisions lock the rows they change.",
  ],
  [
    "Roles are enforced by the API",
    "Customers reach only their own records. Changes by staff are written to an audit log that managers can filter and export.",
  ],
  [
    "Unpaid policies lapse",
    "Nightly jobs mark overdue installments, notify the customer, and lapse a policy after 30 unpaid days. Failed emails are sent again.",
  ],
  [
    "Paperwork is generated",
    "Declaration pages, payment receipts and claim decision letters are PDFs, kept in S3-compatible storage beside uploaded photos.",
  ],
  [
    "Sign-in can ask for a second factor",
    "Authenticator app, email or simulated text message, with recovery codes. Social Security numbers are encrypted in the database.",
  ],
  [
    "More than 1,600 tests",
    "Rating, permissions and simultaneous requests are covered on the server, and whole journeys from quote to closed claim run in a browser.",
  ],
];

const STACK =
  "Python, FastAPI, PostgreSQL, Redis, Celery, MinIO, React, TypeScript, Tailwind, Docker, Nginx";

const darkLink =
  "inline-flex items-center gap-1.5 rounded-sm text-sm font-medium text-slate-200 underline-offset-4 hover:text-white hover:underline focus:outline-none focus-visible:ring-2 focus-visible:ring-indigo-300";

export function LandingPage() {
  const navigate = useNavigate();
  const { isAuthenticated, setAuth, clearAuth } = useAuthStore();
  const [demoError, setDemoError] = useState<string | null>(null);
  const [busyRole, setBusyRole] = useState<string | null>(null);

  const { data: config } = useQuery({
    queryKey: ["public-config"],
    queryFn: async () => {
      const res = await api.get<Envelope<PublicConfig>>("/public/config");
      return res.data.data!;
    },
    staleTime: 60_000,
  });

  async function demoLogin(email: string, password: string, role: string) {
    setDemoError(null);
    setBusyRole(role);
    try {
      // Clear any stale session so the demo persona replaces it cleanly.
      clearAuth();
      const res = await api.post<Envelope<LoginResult>>("/auth/login", {
        email,
        password,
      });
      const result = res.data.data;
      if (!result) throw new Error("Login returned no data.");
      // Shared demo accounts can't enable 2FA, but fall back to the full form if one does.
      if (result.mfa_required || !result.user || !result.tokens) {
        navigate("/login");
        return;
      }
      setAuth(
        result.user,
        result.tokens.access_token,
        result.tokens.refresh_token,
      );
      navigate(
        result.user.must_reset_password ? "/change-password" : "/dashboard",
        { replace: true },
      );
    } catch (error) {
      setDemoError(
        getErrorMessage(
          error,
          "Demo login failed. Is the API up and has the seed been run?",
        ),
      );
    } finally {
      setBusyRole(null);
    }
  }

  const personas = config?.demo_mode_enabled
    ? [...(config.personas ?? [])].sort(
        (a, b) => ORDER.indexOf(a.role) - ORDER.indexOf(b.role),
      )
    : [];
  const apiDocs = apiDocsHref(config?.api_docs_path ?? "/api/docs");

  return (
    <div className="min-h-screen bg-slate-50">
      <header className="border-b border-slate-200 bg-white">
        <div className="mx-auto flex max-w-5xl items-center justify-between px-6 py-4">
          <div className="flex items-center gap-2 font-semibold text-slate-800">
            <ShieldCheck className="h-6 w-6 text-indigo-600" />
            InsureCo
          </div>
          <div className="flex items-center gap-3 text-sm">
            <ThemeToggle />
            {isAuthenticated ? (
              <Link
                to="/dashboard"
                className="font-medium text-indigo-600 hover:underline"
              >
                Go to dashboard
              </Link>
            ) : (
              <>
                <Link to="/login" className="text-slate-600 hover:text-slate-900">
                  Sign in
                </Link>
                <Link to="/register" className={buttonClass("primary", "px-3 py-1.5")}>
                  Register
                </Link>
              </>
            )}
          </div>
        </div>
      </header>

      <main>
        <section className="bg-slate-900 text-white">
          <div className="mx-auto grid max-w-5xl items-center gap-10 px-6 py-12 lg:grid-cols-[1.1fr_1fr] lg:py-16">
            <div className="min-w-0">
              <h1 className="text-3xl font-bold tracking-tight text-balance sm:text-4xl">
                An insurance back office, from first quote to paid claim
              </h1>
              <p className="mt-4 max-w-xl text-base text-slate-300">
                Agents price and sell policies, managers approve them, customers
                file claims, and adjusters decide them. A portfolio project
                you can try in any of these roles.
              </p>
              <div className="mt-6 flex flex-wrap items-center gap-x-6 gap-y-4">
                {personas.length > 0 ? (
                  <a href="#demo" className={buttonClass()}>
                    Try the demo
                  </a>
                ) : (
                  <Link to="/register" className={buttonClass()}>
                    Create an account
                  </Link>
                )}
                {config?.github_repo_url && (
                  <a
                    href={config.github_repo_url}
                    target="_blank"
                    rel="noreferrer"
                    className={darkLink}
                  >
                    Source code
                    <ExternalLink className="h-4 w-4" aria-hidden />
                  </a>
                )}
                <a
                  href={apiDocs}
                  target="_blank"
                  rel="noreferrer"
                  className={darkLink}
                >
                  API docs
                  <ExternalLink className="h-4 w-4" aria-hidden />
                </a>
              </div>
            </div>

            <figure className="min-w-0 rounded-xl border border-slate-200 bg-white p-6 text-slate-800">
              <figcaption>
                <p className="font-semibold">Every price shows its working</p>
                <p className="mt-1 text-sm text-slate-500">{EXAMPLE.driver}</p>
              </figcaption>
              <table className="mt-4 w-full text-sm tabular-nums">
                <tbody className="divide-y divide-slate-100">
                  <tr>
                    <th scope="row" className="py-2 text-left font-normal text-slate-600">
                      Base premium
                    </th>
                    <td className="py-2 text-right">${EXAMPLE.base}.00</td>
                  </tr>
                  {EXAMPLE.factors.map(([name, multiplier]) => (
                    <tr key={name}>
                      <th scope="row" className="py-2 text-left font-normal text-slate-600">
                        {name}
                      </th>
                      <td className="py-2 text-right">× {multiplier.toFixed(2)}</td>
                    </tr>
                  ))}
                </tbody>
                <tfoot className="border-t-2 border-slate-800">
                  <tr>
                    <th scope="row" className="pt-3 text-left font-semibold">
                      Per year
                    </th>
                    <td className="pt-3 text-right text-2xl font-bold">
                      {EXAMPLE.annual}
                    </td>
                  </tr>
                  <tr>
                    <th scope="row" className="pt-1 text-left font-normal text-slate-500">
                      Per month
                    </th>
                    <td className="pt-1 text-right text-slate-500">
                      {EXAMPLE.monthly}
                    </td>
                  </tr>
                </tfoot>
              </table>
            </figure>
          </div>
        </section>

        {personas.length > 0 && (
          <section id="demo" className="scroll-mt-4 border-b border-slate-200 bg-white">
            <div className="mx-auto max-w-5xl px-6 py-12">
              <h2 className="text-2xl font-semibold text-slate-900">
                Follow one policy through four roles
              </h2>
              <p className="mt-2 max-w-2xl text-slate-600">
                One click signs you in, no account needed. Sign out to switch to
                the next role. Visitors share these accounts, so you may see
                what others left behind.
              </p>
              {demoError && (
                <div className="mt-4">
                  <Alert message={demoError} />
                </div>
              )}
              <ol className="mt-6 divide-y divide-slate-200 border-y border-slate-200">
                {personas.map((persona) => (
                  <li
                    key={persona.role}
                    className="flex flex-col gap-3 py-5 sm:flex-row sm:items-center sm:gap-8"
                  >
                    <div className="min-w-0 flex-1">
                      <h3 className="font-semibold text-slate-900">
                        {STEPS[persona.role]?.title ?? persona.label}
                      </h3>
                      <p className="mt-1 max-w-2xl text-sm text-slate-600">
                        {STEPS[persona.role]?.body ?? persona.description}
                      </p>
                    </div>
                    <Button
                      className="w-full shrink-0 sm:w-48"
                      variant="secondary"
                      loading={busyRole === persona.role}
                      onClick={() =>
                        demoLogin(persona.email, persona.password, persona.role)
                      }
                    >
                      Enter as {persona.role.replace(/_/g, " ")}
                    </Button>
                  </li>
                ))}
              </ol>
            </div>
          </section>
        )}

        <section className="mx-auto max-w-5xl px-6 py-12">
          <h2 className="text-2xl font-semibold text-slate-900">
            What happens behind the screens
          </h2>
          <dl className="mt-6 grid gap-x-12 gap-y-7 sm:grid-cols-2">
            {DETAILS.map(([title, body]) => (
              <div key={title}>
                <dt className="font-semibold text-slate-900">{title}</dt>
                <dd className="mt-1 text-sm leading-relaxed text-slate-600">
                  {body}
                </dd>
              </div>
            ))}
          </dl>
          <p className="mt-8 border-t border-slate-200 pt-6 text-sm text-slate-600">
            <span className="font-semibold text-slate-900">Built with</span>{" "}
            {STACK}.
          </p>
        </section>
      </main>

      <footer className="border-t border-slate-200 bg-white">
        <p className="mx-auto max-w-5xl px-6 pt-6 pb-24 text-sm sm:pb-10 text-slate-600">
          InsureCo is a made-up insurer. No insurance is sold and no money moves,
          so please don't enter real personal details. The chat gives scripted
          answers, and its handoff to a person is simulated.
        </p>
      </footer>

      <ChatWidget context="landing" />
    </div>
  );
}
