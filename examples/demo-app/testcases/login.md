# Login

## ACME-020: Locked account cannot sign in
Tags: login, negative
Persona: anonymous
Priority: 2
Start URL: /login.html

Preconditions:
- The visitor is not signed in

| # | Action | Expected |
|---|--------|----------|
| 1 | Enter username {{data.locked_user}} and password {{data.locked_password}}, then click "Log in" | The error "This account is locked. Contact support." is shown |
| 2 | Check the current page | The visitor stays on the sign-in page and is not signed in |
