"""Every sentence the owner hears that carries a number is built here, by code.

HLD invariant 2 and Design Review finding 7: the model never writes read-back text
or spoken numbers. Read-back and result sentences come from the validated proposal
or the committed entry.
"""
from __future__ import annotations


def inr(paise: int) -> str:
    """Format paise as rupees with Indian digit grouping: 145000 -> '₹1,450'."""
    rupees, rem = divmod(abs(paise), 100)
    s = str(rupees)
    if len(s) > 3:
        head, tail = s[:-3], s[-3:]
        groups = []
        while len(head) > 2:
            groups.insert(0, head[-2:])
            head = head[:-2]
        if head:
            groups.insert(0, head)
        s = ",".join(groups) + "," + tail
    out = f"₹{s}" if rem == 0 else f"₹{s}.{rem:02d}"
    return f"-{out}" if paise < 0 else out


def credit_readback(amount_paise: int, item: str, say_name: str) -> str:
    return f"{inr(amount_paise)}, {item}, {say_name}. Confirm karenge?"


def payment_readback(amount_paise: int, say_name: str) -> str:
    return f"{inr(amount_paise)} mile {say_name} se. Sahi hai?"


def balance_phrase(balance_paise: int) -> str:
    """Decision Log D7: a negative balance is money the customer paid ahead: 'advance ₹X'."""
    if balance_paise < 0:
        return f"advance {inr(-balance_paise)}"
    return f"{inr(balance_paise)} baaki"


def committed_text(balance_paise: int) -> str:
    if balance_paise < 0:
        return f"Ho gaya. {balance_phrase(balance_paise).capitalize()} hai."
    return f"Ho gaya. Total {balance_phrase(balance_paise)}."


def balance_text(say_name: str, balance_paise: int) -> str:
    return f"{say_name} ka {balance_phrase(balance_paise)} hai."


def mismatch_text(heard_inr: int) -> str:
    return f"Customer ne {inr(heard_inr * 100)} bola. Phir se?"


UNCLEAR_TEXT = "Ek baar aur boliye."
REJECTED_TEXT = "Customer ne mana kiya."
EXPIRED_TEXT = "Time khatam, phir se boliye."
CLIP_REUSED_TEXT = "Ye recording pehle use ho chuki hai. Phir se boliye."
RETRY_TEXT = "Phir se boliye."
NOT_SAVED_TEXT = "Abhi save nahi hua."
OUT_OF_SCOPE_TEXT = "Ye khate ka kaam nahi hai. Udhaar, payment ya hisaab boliye."
NAME_AGAIN_TEXT = "Kaunse customer? Naam phir se boliye."
AMOUNT_AGAIN_TEXT = "Kitne rupaye? Phir se boliye."
CONFUSABLE_TEXT = {(7, 60): "Saat rupaye ya saath rupaye? English mein boliye: seven ya sixty.",
                   (17, 70): "Satrah rupaye ya sattar rupaye? English mein boliye: seventeen ya seventy."}
PROOF_NOT_READY_TEXT = "Proof bhejna abhi chalu nahi hua."
PROOF_SENT_TEXT = "Proof WhatsApp par bhej diya."
PROOF_NO_WINDOW_TEXT = "Customer ne 24 ghante mein message nahi kiya. Pehle reminder bhejiye."
PROOF_NO_PROOF_TEXT = "Is entry par customer ki awaaz nahi hai. Proof nahi bhej sakte."
PROOF_NO_PHONE_TEXT = "Is customer ka WhatsApp number nahi hai."
REMINDER_SENT_TEXT = "Reminder WhatsApp par bhej diya."
REMINDER_NOTHING_DUE_TEXT = "Is customer ka kuch baaki nahi hai."


def full_name(customer: dict) -> str:
    """The customer's full stored name for every read-back, receipt and question ("Ramesh Sharma ji"),
    never a short form like "Sharma ji", so owner and customer hear which Sharma before confirming.
    say_name is used only when it contains every word of the stored name."""
    name = (customer.get("name") or "").strip()
    say = (customer.get("say_name") or "").strip()
    if say and set(name.lower().split()) <= set(say.lower().split()):
        return say
    return name or say


def which_customer_text(names: list[str]) -> str:
    """Clarify question, built here from the shop's customers (full names), never by the model."""
    if not names:
        return NAME_AGAIN_TEXT
    if len(names) == 1:
        return f"{names[0]}? Naam phir se boliye."
    return f"Kaunse? {' ya '.join(names[:3])}?"


def daily_summary_text(credit_paise: int, collected_paise: int) -> str:
    return f"Aaj {inr(credit_paise)} udhaar diya, {inr(collected_paise)} wapas aaye."
