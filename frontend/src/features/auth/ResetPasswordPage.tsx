import { useEffect, useState } from "react";
import type { ReactNode } from "react";
import { useForm } from "react-hook-form";
import { zodResolver } from "@hookform/resolvers/zod";
import { z } from "zod";
import { Link, useNavigate, useSearchParams } from "react-router-dom";
import { ShieldCheck } from "lucide-react";
import { api, getErrorMessage } from "../../lib/api";
import { PASSWORD_TOO_LONG_MESSAGE, fitsPasswordByteLimit } from "../../lib/password";
import { Alert, Button, Field, Input, Notice } from "../../components/ui";
import type { Envelope } from "../../types";

const schema = z
  .object({
    new_password: z
      .string()
      .min(8, "Use at least 8 characters.")
      .refine(fitsPasswordByteLimit, PASSWORD_TOO_LONG_MESSAGE),
    confirm_password: z.string().min(1, "Confirm your new password."),
  })
  .refine((v) => v.new_password === v.confirm_password, {
    message: "Passwords do not match.",
    path: ["confirm_password"],
  });

type FormValues = z.infer<typeof schema>;

const linkClass = "text-center text-sm font-medium text-indigo-600 hover:underline";

export function ResetPasswordPage() {
  const navigate = useNavigate();
  const [searchParams] = useSearchParams();
  // Keep the token in memory only, then drop it from the address bar so it
  // doesn't linger in browser history or get shared by copying the URL.
  const [token] = useState(() => searchParams.get("token") ?? "");
  const [serverError, setServerError] = useState<string | null>(null);
  const [done, setDone] = useState<string | null>(null);

  useEffect(() => {
    if (searchParams.has("token")) {
      navigate("/reset-password", { replace: true });
    }
  }, [navigate, searchParams]);

  const {
    register,
    handleSubmit,
    formState: { errors, isSubmitting },
  } = useForm<FormValues>({ resolver: zodResolver(schema) });

  async function onSubmit(values: FormValues) {
    setServerError(null);
    try {
      const res = await api.post<Envelope<{ message: string }>>("/auth/reset-password", {
        token,
        new_password: values.new_password,
      });
      setDone(res.data.data?.message ?? "Your password has been reset.");
    } catch (error) {
      setServerError(getErrorMessage(error, "Unable to reset password."));
    }
  }

  let content: ReactNode;
  if (done) {
    content = (
      <>
        <Notice tone="success">{done}</Notice>
        <Link to="/login" className={linkClass}>
          Go to sign in
        </Link>
      </>
    );
  } else if (!token) {
    content = (
      <>
        <Alert message="This reset link is incomplete. Request a new one." />
        <Link to="/forgot-password" className={linkClass}>
          Request a new link
        </Link>
      </>
    );
  } else {
    content = (
      <form onSubmit={handleSubmit(onSubmit)} className="flex flex-col gap-4">
        {serverError && <Alert message={serverError} />}
        <Field label="New password" htmlFor="new_password" error={errors.new_password?.message}>
          <Input
            id="new_password"
            type="password"
            autoComplete="new-password"
            {...register("new_password")}
          />
        </Field>
        <Field
          label="Confirm new password"
          htmlFor="confirm_password"
          error={errors.confirm_password?.message}
        >
          <Input
            id="confirm_password"
            type="password"
            autoComplete="new-password"
            {...register("confirm_password")}
          />
        </Field>
        <Button type="submit" loading={isSubmitting}>
          Reset password
        </Button>
        {serverError && (
          <Link to="/forgot-password" className={linkClass}>
            Request a new link
          </Link>
        )}
      </form>
    );
  }

  return (
    <div className="flex min-h-screen items-center justify-center bg-slate-100 px-4">
      <div className="w-full max-w-md">
        <div className="mb-6 flex flex-col items-center gap-2">
          <ShieldCheck className="h-10 w-10 text-indigo-600" />
          <h1 className="text-2xl font-bold text-slate-800">Choose a new password</h1>
        </div>
        <div className="flex flex-col gap-4 rounded-xl border border-slate-200 bg-white p-8 shadow-sm">
          {content}
        </div>
      </div>
    </div>
  );
}
