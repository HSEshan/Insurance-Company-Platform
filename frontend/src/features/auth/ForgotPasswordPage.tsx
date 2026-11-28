import { useState } from "react";
import { useForm } from "react-hook-form";
import { zodResolver } from "@hookform/resolvers/zod";
import { z } from "zod";
import { Link } from "react-router-dom";
import { ShieldCheck } from "lucide-react";
import { api, getErrorMessage } from "../../lib/api";
import { Alert, Button, Field, Input, Notice } from "../../components/ui";
import type { Envelope } from "../../types";

const schema = z.object({
  email: z.email("Enter a valid email address."),
});

type FormValues = z.infer<typeof schema>;

export function ForgotPasswordPage() {
  const [serverError, setServerError] = useState<string | null>(null);
  const [sentMessage, setSentMessage] = useState<string | null>(null);

  const {
    register,
    handleSubmit,
    formState: { errors, isSubmitting },
  } = useForm<FormValues>({ resolver: zodResolver(schema) });

  async function onSubmit(values: FormValues) {
    setServerError(null);
    try {
      const res = await api.post<Envelope<{ message: string }>>(
        "/auth/forgot-password",
        values,
      );
      setSentMessage(res.data.data?.message ?? "Check your email for a reset link.");
    } catch (error) {
      setServerError(getErrorMessage(error, "Unable to send a reset link."));
    }
  }

  return (
    <div className="flex min-h-screen items-center justify-center bg-slate-100 px-4">
      <div className="w-full max-w-md">
        <div className="mb-6 flex flex-col items-center gap-2">
          <ShieldCheck className="h-10 w-10 text-indigo-600" />
          <h1 className="text-2xl font-bold text-slate-800">Forgot your password?</h1>
          <p className="text-center text-sm text-slate-500">
            Enter your email and we&apos;ll send you a link to choose a new one.
          </p>
        </div>
        <div className="flex flex-col gap-4 rounded-xl border border-slate-200 bg-white p-8 shadow-sm">
          {sentMessage ? (
            <Notice tone="success">{sentMessage}</Notice>
          ) : (
            <form onSubmit={handleSubmit(onSubmit)} className="flex flex-col gap-4">
              {serverError && <Alert message={serverError} />}
              <Field label="Email" htmlFor="email" error={errors.email?.message}>
                <Input id="email" type="email" autoComplete="email" {...register("email")} />
              </Field>
              <Button type="submit" loading={isSubmitting}>
                Send reset link
              </Button>
            </form>
          )}
          <p className="text-center text-sm text-slate-500">
            <Link to="/login" className="font-medium text-indigo-600 hover:underline">
              ← Back to sign in
            </Link>
          </p>
        </div>
      </div>
    </div>
  );
}
