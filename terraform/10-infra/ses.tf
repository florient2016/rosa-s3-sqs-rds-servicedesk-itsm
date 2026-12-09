# Optional: the sender identity of the notifications in Amazon SES.
# AWS sends a verification e-mail to this address: click the link once.
# A new SES account is in the "sandbox": it can only send TO verified
# addresses too, 200 e-mails a day. Ask AWS to leave the sandbox for real use
# (console SES > Account dashboard > Request production access).
resource "aws_sesv2_email_identity" "sender" {
  count          = var.notification_sender == "" ? 0 : 1
  email_identity = var.notification_sender
}
