import { Suspense, useState } from "react";
import { NavLink, Outlet, useNavigate } from "react-router-dom";
import {
  BarChart3,
  ClipboardList,
  CreditCard,
  FileText,
  KeyRound,
  LayoutDashboard,
  LogOut,
  Menu,
  ScrollText,
  Settings,
  Shield,
  ShieldCheck,
  UserCircle,
  Users,
} from "lucide-react";
import { useAuthStore } from "../../stores/authStore";
import { getErrorMessage, logoutSession } from "../../lib/api";
import { NotificationBell } from "../../features/notifications/NotificationBell";
import type { UserRole } from "../../types";
import { PageFallback } from "../lazyPage";
import { ThemeToggle } from "../ThemeToggle";

interface NavItem {
  to: string;
  label: string;
  icon: typeof LayoutDashboard;
  roles?: UserRole[];
}

const NAV_ITEMS: NavItem[] = [
  { to: "/dashboard", label: "Dashboard", icon: LayoutDashboard },
  {
    to: "/quotes",
    label: "Quotes",
    icon: FileText,
    roles: ["customer", "agent", "manager", "super_admin"],
  },
  {
    to: "/policies",
    label: "Policies",
    icon: Shield,
    roles: ["customer", "agent", "adjuster", "manager", "super_admin"],
  },
  {
    to: "/claims",
    label: "Claims",
    icon: ClipboardList,
    roles: ["customer", "agent", "adjuster", "manager", "super_admin"],
  },
  {
    to: "/payments",
    label: "Payments",
    icon: CreditCard,
    roles: ["customer", "agent", "manager", "super_admin"],
  },
  {
    to: "/customers",
    label: "Customers",
    icon: Users,
    roles: ["agent", "manager", "super_admin"],
  },
  {
    to: "/reports",
    label: "Reports",
    icon: BarChart3,
    roles: ["manager", "super_admin"],
  },
  {
    to: "/audit",
    label: "Audit log",
    icon: ScrollText,
    roles: ["manager", "super_admin"],
  },
  {
    to: "/admin",
    label: "Staff admin",
    icon: Settings,
    roles: ["super_admin"],
  },
  { to: "/profile", label: "My Profile", icon: UserCircle },
  { to: "/security", label: "Security", icon: KeyRound },
];

export function AppLayout() {
  const { user, clearAuth } = useAuthStore();
  const navigate = useNavigate();
  // Below `md` the sidebar is a top bar and the links sit behind a button.
  const [menuOpen, setMenuOpen] = useState(false);

  const visibleItems = NAV_ITEMS.filter(
    (item) => !item.roles || (user && item.roles.includes(user.role)),
  );

  async function handleLogout() {
    try {
      await logoutSession();
    } catch (error) {
      // Logout is best-effort; clear local state regardless.
      console.warn(getErrorMessage(error));
    }
    clearAuth();
    navigate("/login", { replace: true });
  }

  return (
    <div className="flex min-h-screen flex-col md:flex-row">
      <a
        href="#main"
        className="sr-only focus:not-sr-only focus:fixed focus:left-2 focus:top-2 focus:z-50 focus:bg-white focus:p-3"
        onClick={() => document.getElementById("main")?.focus()}
      >
        Skip to content
      </a>
      <aside className="flex shrink-0 flex-col bg-slate-900 text-slate-100 md:w-64">
        <div className="flex items-center gap-2 px-4 py-3 text-lg font-semibold md:px-6 md:py-5">
          <ShieldCheck className="h-6 w-6 text-indigo-400" />
          <span>InsureCo</span>
          <button
            type="button"
            aria-expanded={menuOpen}
            aria-controls="main-menu"
            onClick={() => setMenuOpen((v) => !v)}
            className="ml-auto flex items-center gap-2 rounded-lg px-3 py-2 text-sm font-medium text-slate-300 hover:bg-slate-800 md:hidden"
          >
            <Menu className="h-5 w-5" />
            Menu
          </button>
        </div>
        <div
          id="main-menu"
          className={`${menuOpen ? "flex" : "hidden"} flex-1 flex-col md:flex`}
        >
          <nav className="flex-1 space-y-1 px-3">
            {visibleItems.map(({ to, label, icon: Icon }) => (
              <NavLink
                key={to}
                to={to}
                onClick={() => setMenuOpen(false)}
                className={({ isActive }) =>
                  `flex items-center gap-3 rounded-lg px-3 py-2 text-sm font-medium transition ${
                    isActive
                      ? "bg-indigo-600 text-white"
                      : "text-slate-300 hover:bg-slate-800"
                  }`
                }
              >
                <Icon className="h-5 w-5" />
                {label}
              </NavLink>
            ))}
          </nav>
          <button
            onClick={handleLogout}
            className="flex items-center gap-3 px-6 py-4 text-sm text-slate-300 hover:bg-slate-800"
          >
            <LogOut className="h-5 w-5" />
            Sign out
          </button>
        </div>
      </aside>

      <div className="flex min-w-0 flex-1 flex-col">
        <header className="flex items-center justify-between gap-4 border-b border-slate-200 bg-white px-4 py-4 md:px-8">
          <h1 className="font-semibold md:text-lg text-slate-800">
            Insurance Management Platform
          </h1>
          {user && (
            <div className="flex items-center gap-4">
              <ThemeToggle />
              <NotificationBell />
              <div className="text-right">
                <p className="text-sm font-medium text-slate-800">
                  {user.first_name} {user.last_name}
                </p>
                <p className="text-xs capitalize text-slate-500">
                  {user.role.replace(/_/g, " ")}
                </p>
              </div>
            </div>
          )}
        </header>
        <main id="main" tabIndex={-1} className="flex-1 overflow-y-auto p-4 md:p-8">
          {/* Keeps the shell on screen while a lazily loaded page arrives. */}
          <Suspense fallback={<PageFallback />}>
            <Outlet />
          </Suspense>
        </main>
      </div>
    </div>
  );
}
