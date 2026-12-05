import { useEffect, useState } from "react";
import { confirmBankCard, confirmCheckout } from "../api";
import { useI18n } from "../i18n";
import { TIER_LABEL } from "../plans";
import type { SubscriptionActivation } from "../types";

type Phase =
  | { kind: "confirming" }
  | { kind: "done"; result: SubscriptionActivation }
  | { kind: "failed"; message: string };

type Return = { provider: "stripe" | "bank"; id: string };

// Stripe comes back with ?checkout=<session id>; the bank's card page
// with ?bank=1&orderId=... .
function checkoutReturnFromUrl(): Return | null {
  const params = new URLSearchParams(window.location.search);
  const stripe = params.get("checkout");
  if (stripe) return { provider: "stripe", id: stripe };
  const bank = params.get("bank") ? params.get("orderId") : null;
  return bank ? { provider: "bank", id: bank } : null;
}

// Where a bank card renewal is cancelled (a private link with the subscription id).
const CANCEL_PAGE = "https://www.crmscoring.com/cancel.html";

const CONFIRM = { stripe: confirmCheckout, bank: confirmBankCard };

// The buyer comes back to /?checkout=<session id> after paying. This
// confirms the payment, shows the outcome (workspace upgraded, or the license
// key for a self-hosted install) and then drops the id from the URL.
export function CheckoutReturn({ onDone }: { onDone: () => void }) {
  const { t } = useI18n();
  const [checkoutReturn] = useState(checkoutReturnFromUrl);
  const [phase, setPhase] = useState<Phase>({ kind: "confirming" });
  const [copied, setCopied] = useState(false);

  useEffect(() => {
    if (!checkoutReturn) return;
    let cancelled = false;
    CONFIRM[checkoutReturn.provider](checkoutReturn.id).then(
      (result) => !cancelled && setPhase({ kind: "done", result }),
      (err) =>
        !cancelled &&
        setPhase({ kind: "failed", message: err instanceof Error ? err.message : t("ret.errConfirm") }),
    );
    return () => {
      cancelled = true;
    };
  }, [checkoutReturn, t]);

  if (!checkoutReturn) return null;

  function close() {
    const params = new URLSearchParams(window.location.search);
    for (const name of ["checkout", "bank", "orderId"]) params.delete(name);
    const query = params.toString();
    window.history.replaceState(null, "", window.location.pathname + (query ? `?${query}` : "") + window.location.hash);
    onDone();
  }

  async function copyKey(key: string) {
    try {
      await navigator.clipboard.writeText(key);
      setCopied(true);
    } catch {
      setCopied(false);
    }
  }

  return (
    <div className="mb-5 rounded-lg border border-border bg-panel p-4 text-sm text-text shadow-sm" role="status">
      {phase.kind === "confirming" && <p className="text-text/75">{t("ret.confirming")}</p>}

      {phase.kind === "failed" && (
        <div className="flex flex-wrap items-center justify-between gap-3">
          <p className="text-hot">
            {phase.message} {t("ret.ifCharged")}
          </p>
          <button className="text-xs text-text/70 underline hover:text-heading" onClick={close}>
            {t("common.close")}
          </button>
        </div>
      )}

      {phase.kind === "done" && phase.result.workspace_upgraded && phase.result.status === "ok" && (
        <div className="flex flex-wrap items-center gap-3">
          <p className="text-heading">
            {t("ret.upgraded", { tier: TIER_LABEL[phase.result.tier] })}
          </p>
          <button className="rounded-md bg-accent px-3 py-1 text-xs font-medium text-white" onClick={close}>
            {t("common.continue")}
          </button>
        </div>
      )}

      {phase.kind === "done" && !phase.result.workspace_upgraded && phase.result.status === "ok" && (
        <div className="space-y-2">
          <p className="text-heading">
            {phase.result.email.includes("@")
              ? t("ret.keyIntroEmailed", { email: phase.result.email })
              : t("ret.keyIntro")}
          </p>
          <div className="flex items-center gap-2">
            <code className="block flex-1 truncate rounded bg-accent-soft px-2 py-1 font-mono text-xs text-heading">
              {phase.result.license_key}
            </code>
            <button
              className="rounded-md border border-accent/40 px-3 py-1 text-xs font-medium text-accent hover:bg-accent-soft"
              onClick={() => copyKey((phase.result as { license_key: string }).license_key)}
            >
              {copied ? t("common.copied") : t("common.copy")}
            </button>
          </div>
          <p className="text-xs text-text/75">{t("ret.keyHowTo")}</p>
          {phase.result.renews && phase.result.subscription_id && (
            <p className="text-xs text-text/75">
              {t("ret.renews")}{" "}
              <a
                className="text-accent underline"
                href={`${CANCEL_PAGE}?id=${encodeURIComponent(phase.result.subscription_id)}`}
                target="_blank"
                rel="noopener noreferrer"
              >
                {t("ret.cancelLink")}
              </a>
            </p>
          )}
          <button className="text-xs text-text/70 underline hover:text-heading" onClick={close}>
            {t("common.close")}
          </button>
        </div>
      )}

      {phase.kind === "done" && phase.result.status === "duplicate" && (
        <div className="flex flex-wrap items-center justify-between gap-3">
          <p className="text-heading">{t("ret.duplicate")}</p>
          <button className="text-xs text-text/70 underline hover:text-heading" onClick={close}>
            {t("common.close")}
          </button>
        </div>
      )}
    </div>
  );
}
