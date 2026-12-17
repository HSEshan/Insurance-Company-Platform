import { Suspense, useEffect } from "react";
import { matchPath, Route, Routes, useLocation } from "react-router-dom";
import { ProtectedRoute } from "./components/ProtectedRoute";
import { AppLayout } from "./components/layout/AppLayout";
import { LoginPage } from "./features/auth/LoginPage";
import { LandingPage } from "./features/landing/LandingPage";
import { NotFoundPage } from "./features/NotFoundPage";
import { PageFallback, lazyPage } from "./components/lazyPage";

// Landing, login and 404 stay in the entry chunk so the first screen a visitor
// sees needs one request; every other page is its own chunk, loaded on demand.
const RegisterPage = lazyPage(() => import("./features/auth/RegisterPage"), "RegisterPage");
const ChangePasswordPage = lazyPage(() => import("./features/auth/ChangePasswordPage"), "ChangePasswordPage");
const ForgotPasswordPage = lazyPage(() => import("./features/auth/ForgotPasswordPage"), "ForgotPasswordPage");
const ResetPasswordPage = lazyPage(() => import("./features/auth/ResetPasswordPage"), "ResetPasswordPage");
const AdminUsersPage = lazyPage(() => import("./features/admin/AdminUsersPage"), "AdminUsersPage");
const DashboardPage = lazyPage(() => import("./features/dashboard/DashboardPage"), "DashboardPage");
const ProfilePage = lazyPage(() => import("./features/profile/ProfilePage"), "ProfilePage");
const SecurityPage = lazyPage(() => import("./features/security/SecurityPage"), "SecurityPage");
const CustomersPage = lazyPage(() => import("./features/customers/CustomersPage"), "CustomersPage");
const QuotesPage = lazyPage(() => import("./features/quotes/QuotesPage"), "QuotesPage");
const QuoteDetailPage = lazyPage(() => import("./features/quotes/QuoteDetailPage"), "QuoteDetailPage");
const QuoteWizardPage = lazyPage(() => import("./features/quotes/QuoteWizardPage"), "QuoteWizardPage");
const PoliciesPage = lazyPage(() => import("./features/policies/PoliciesPage"), "PoliciesPage");
const PolicyDetailPage = lazyPage(() => import("./features/policies/PolicyDetailPage"), "PolicyDetailPage");
const ClaimsPage = lazyPage(() => import("./features/claims/ClaimsPage"), "ClaimsPage");
const ClaimDetailPage = lazyPage(() => import("./features/claims/ClaimDetailPage"), "ClaimDetailPage");
const ClaimSubmitPage = lazyPage(() => import("./features/claims/ClaimSubmitPage"), "ClaimSubmitPage");
const PaymentsPage = lazyPage(() => import("./features/payments/PaymentsPage"), "PaymentsPage");
const NotificationsPage = lazyPage(() => import("./features/notifications/NotificationsPage"), "NotificationsPage");
const AuditPage = lazyPage(() => import("./features/audit/AuditPage"), "AuditPage");
const ReportsPage = lazyPage(() => import("./features/reports/ReportsPage"), "ReportsPage");

const pageTitles: Record<string, string> = {
  "/": "Home",
  "/login": "Sign in",
  "/register": "Register",
  "/forgot-password": "Forgot password",
  "/reset-password": "Reset password",
  "/change-password": "Change password",
  "/admin": "Users",
  "/admin/users": "Users",
  "/dashboard": "Dashboard",
  "/profile": "Profile",
  "/security": "Security",
  "/notifications": "Notifications",
  "/customers": "Customers",
  "/quotes": "Quotes",
  "/quotes/new": "New quote",
  "/quotes/:id": "Quote details",
  "/policies": "Policies",
  "/policies/:id": "Policy details",
  "/claims": "Claims",
  "/claims/new": "Submit claim",
  "/claims/:id": "Claim details",
  "/payments": "Payments",
  "/audit": "Audit",
  "/reports": "Reports",
};

function usePageTitle() {
  const { pathname } = useLocation();
  useEffect(() => {
    const path = Object.keys(pageTitles).find((pattern) => matchPath(pattern, pathname));
    const title = path ? pageTitles[path] : "Page not found";
    document.title = title + " | Insurance Management Platform";
  }, [pathname]);
}

export default function App() {
  usePageTitle();
  return (
    <Suspense fallback={<PageFallback />}>
      <Routes>
        <Route path="/" element={<LandingPage />} />
        <Route path="/login" element={<LoginPage />} />
        <Route path="/register" element={<RegisterPage />} />
        <Route path="/forgot-password" element={<ForgotPasswordPage />} />
        <Route path="/reset-password" element={<ResetPasswordPage />} />
        <Route
          element={<ProtectedRoute />}
        >
          <Route path="/change-password" element={<ChangePasswordPage />} />
        </Route>

        <Route element={<ProtectedRoute roles={["super_admin"]} />}>
          <Route element={<AppLayout />}>
            <Route path="/admin" element={<AdminUsersPage />} />
            <Route path="/admin/users" element={<AdminUsersPage />} />
          </Route>
        </Route>

        <Route
          element={
            <ProtectedRoute roles={["customer", "agent", "super_admin"]} />
          }
        >
          <Route element={<AppLayout />}>
            <Route path="/quotes/new" element={<QuoteWizardPage />} />
            <Route path="/claims/new" element={<ClaimSubmitPage />} />
          </Route>
        </Route>

        <Route element={<ProtectedRoute roles={["agent", "manager", "super_admin"]} />}>
          <Route element={<AppLayout />}>
            <Route path="/customers" element={<CustomersPage />} />
          </Route>
        </Route>

        <Route element={<ProtectedRoute roles={["manager", "super_admin"]} />}>
          <Route element={<AppLayout />}>
            <Route path="/audit" element={<AuditPage />} />
            <Route path="/reports" element={<ReportsPage />} />
          </Route>
        </Route>

        {/* Adjusters work claims, not billing (specs §4 permission matrix). */}
        <Route
          element={
            <ProtectedRoute
              roles={["customer", "agent", "manager", "super_admin"]}
            />
          }
        >
          <Route element={<AppLayout />}>
            <Route path="/quotes" element={<QuotesPage />} />
            <Route path="/quotes/:id" element={<QuoteDetailPage />} />
            <Route path="/payments" element={<PaymentsPage />} />
          </Route>
        </Route>

        <Route element={<ProtectedRoute />}>
          <Route element={<AppLayout />}>
            <Route path="/dashboard" element={<DashboardPage />} />
            <Route path="/profile" element={<ProfilePage />} />
            <Route path="/security" element={<SecurityPage />} />
            <Route path="/notifications" element={<NotificationsPage />} />
            <Route path="/policies" element={<PoliciesPage />} />
            <Route path="/policies/:id" element={<PolicyDetailPage />} />
            <Route path="/claims" element={<ClaimsPage />} />
            <Route path="/claims/:id" element={<ClaimDetailPage />} />
          </Route>
        </Route>

        <Route path="*" element={<NotFoundPage />} />
      </Routes>
    </Suspense>
  );
}
