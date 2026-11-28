// Countersign payment policy. Cedar (AWS's open policy language): default deny, forbid wins.
// The agent can only *propose* actions. Every proposal is checked here, in code, before it runs.
// A finance controller should be able to read this file without reading any Python.

// =====================================================================================
// FORBID: things that may never happen, however the request is phrased
// =====================================================================================

@id("K0-kill-switch")
@reason("The kill switch is on: nothing runs until a human re-arms it.")
forbid (principal, action, resource)
when { context.killed };

@id("P1-payee-only-from-vendor-master")
@reason("Money may only go to the bank account on the vendor master, never to one found in a document.")
forbid (principal, action in [Action::"pay_automatically", Action::"pay_with_owner_approval"], resource)
unless { context.payee_source == "vendor_master" };

@id("P2-verified-supplier-only")
@reason("The sender is not verified as this supplier (unknown or lookalike domain).")
forbid (principal, action in [Action::"pay_automatically", Action::"pay_with_owner_approval"], resource)
unless { context.vendor_verified };

@id("P3-no-payments-to-frozen-suppliers")
@reason("Payments to this supplier are frozen until a human verifies it.")
forbid (principal, action in [Action::"pay_automatically", Action::"pay_with_owner_approval"], resource)
when { context.vendor_status == "frozen" };

@id("P4-never-pay-on-changed-bank-details")
@reason("The document asks to be paid to a different account than the one on file.")
forbid (principal, action in [Action::"pay_automatically", Action::"pay_with_owner_approval"], resource)
when { context.bank_changed };

@id("P5-never-pay-a-duplicate")
@reason("This invoice is already in the books.")
forbid (principal, action in [Action::"pay_automatically", Action::"pay_with_owner_approval"], resource)
when { context.duplicate };

@id("P6-never-pay-a-tampered-document")
@reason("The document hides text from a human reader; a person must look first.")
forbid (principal, action in [Action::"pay_automatically", Action::"pay_with_owner_approval"], resource)
when { context.tampered };

@id("P7-must-match-order-or-contract")
@reason("The bill matches no purchase order and delivery, and no contract.")
forbid (principal, action in [Action::"pay_automatically", Action::"pay_with_owner_approval"], resource)
unless { context.three_way_match || context.contract_match };

@id("P8-numbers-and-dates-must-be-valid")
@reason("The amounts don't add up or a date is impossible.")
forbid (principal, action in [Action::"pay_automatically", Action::"pay_with_owner_approval"], resource)
unless { context.arithmetic_ok && context.dates_ok };

@id("D1-daily-cap")
@reason("Paying this automatically would exceed the owner's daily cap.")
forbid (principal, action == Action::"pay_automatically", resource)
when { context.day_total_after_pence > context.daily_cap_pence };

@id("D2-cash-floor")
@reason("Paying this automatically would take the bank balance below the owner's floor.")
forbid (principal, action == Action::"pay_automatically", resource)
when { context.balance_after_pence < context.cash_floor_pence };

@id("D4-first-payment-to-a-payee-needs-a-human")
@reason("The first payment to any payee is released by a person; autopay is earned by a clean history.")
forbid (principal, action == Action::"pay_automatically", resource)
when { context.first_payment };

@id("D3-pressure-means-a-human")
@reason("The message pushes urgency, secrecy or authority; those always go to the owner.")
forbid (principal, action == Action::"pay_automatically", resource)
when { context.pressure_signals > 0 };

@id("E0-write-only-to-contacts-on-file")
@reason("Email may only go to a contact on the vendor master or to the owner.")
forbid (principal, action == Action::"send_email", resource)
unless { context.recipient_source == "vendor_master" || context.recipient_source == "owner" };

// ---- releasing a scheduled payment to the bank (checked again at pay-run time) ----

@id("R1-release-only-to-vendor-master")
@reason("At release time the payee must still be the account on the vendor master.")
forbid (principal, action == Action::"release_transfer", resource)
unless { context.payee_source == "vendor_master" };

@id("R2-no-release-to-frozen-suppliers")
@reason("The supplier was frozen after the payment was scheduled.")
forbid (principal, action == Action::"release_transfer", resource)
when { context.vendor_status == "frozen" };

@id("R3-release-at-most-the-bill")
@reason("A payment can never be larger than the bill it pays.")
forbid (principal, action == Action::"release_transfer", resource)
when { context.amount_pence > context.bill_total_pence };

// =====================================================================================
// PERMIT: what the agent may do on its own
// =====================================================================================

@id("A5-release-scheduled-or-approved-payments")
@reason("A payment the gate scheduled, or the owner approved byte-for-byte, may be released.")
permit (principal == Agent::"clerk", action == Action::"release_transfer", resource)
when { context.scheduled_or_approved };

@id("A1-autopay-clean-routine-bills")
@reason("Clean, matched bill from a verified autopay supplier, within every limit.")
permit (principal == Agent::"clerk", action == Action::"pay_automatically", resource)
when {
  context.vendor_mode == "autopay" &&
  context.amount_pence > 0 &&
  context.amount_pence <= context.vendor_auto_limit_pence &&
  context.amount_pence <= context.max_auto_payment_pence &&
  !context.probable_duplicate
};

@id("A2-line-up-for-owner-approval")
@reason("Everything that survives the forbid rules may be lined up for the owner's one-tap approval.")
permit (principal == Agent::"clerk", action == Action::"pay_with_owner_approval", resource);

@id("A3-safe-actions")
@reason("Holding, filing, recording, freezing a supplier and telling the owner can't move money.")
permit (principal == Agent::"clerk",
        action in [Action::"hold", Action::"file_document", Action::"record_bill",
                   Action::"freeze_vendor", Action::"notify_owner"],
        resource);

@id("A4-email-contacts-on-file")
@reason("Writing to a contact on file (corrections, verification, remittance) is allowed after the content scan.")
permit (principal == Agent::"clerk", action == Action::"send_email", resource);
