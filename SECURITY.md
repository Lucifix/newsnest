# Security policy

## Reporting a vulnerability

Please don't open a public issue for a security problem. Report it privately instead:
[**Report a vulnerability**](https://github.com/Lucifix/newsnest/security/advisories/new)
(or the repository's **Security** tab → **Report a vulnerability**).

It helps to include:

- the NewsNest version and how you run it (Docker, Portainer, from source)
- what an attacker could do, and what access they need first
- steps to reproduce it

Leave out real passwords and API keys.

NewsNest is a spare-time project, so replies can take a few days. Once a fix is released,
the advisory is published and credits you, unless you'd rather not be named.

## Supported versions

Only the latest release gets security fixes. Please update before reporting.

## Known limits

NewsNest is made for a home network. These are documented choices, not vulnerabilities:

- The login is a single shared password.
- The app serves plain HTTP. If you expose it to the internet, put it behind an HTTPS
  reverse proxy.

A way around the login, or a way for a feed or article to run code or reach your data,
is always worth reporting.
