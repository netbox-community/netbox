# Microsoft Entra ID

This guide explains how to configure single sign-on (SSO) support for NetBox using [Microsoft Entra ID](https://www.microsoft.com/en-us/security/business/identity-access/microsoft-entra-id) as an authentication backend.

## Entra ID Configuration

### 1. Create a test user (optional)

Create a new user in AD to be used for testing. You can skip this step if you already have a suitable account created.

### 2. Create an app registration

Under the Azure Active Directory dashboard, navigate to **Add > App registration**.

![Add an app registration](../../media/authentication/azure_ad_add_app_registration.png)

Enter a name for the registration (e.g. "NetBox") and select the supported account types. To allow only accounts in your own organization, select the "single tenant" option. This guide uses the single-tenant option.

Under "Redirect URI", select "Web" for the platform and enter the path to your NetBox installation, ending with `/oauth/complete/azuread-tenant-oauth2/`. Note that this URI **must** begin with `https://` unless you are referencing localhost (for development purposes).

![App registration parameters](../../media/authentication/azure_ad_app_registration.png)

Once finished, make note of the application (client) ID and the directory (tenant) ID; these will be used when configuring NetBox.

![Completed app registration](../../media/authentication/azure_ad_app_registration_created.png)

!!! tip "Multitenant authentication"
    To allow accounts from any Entra ID organization, select a "multitenant" option instead, and end the redirect URI with `/oauth/complete/azuread-oauth2/`. Then configure the `AzureADOAuth2` backend in NetBox, as shown [below](#1-enter-configuration-parameters). This backend signs users in through Entra ID's `common` endpoint, so it isn't limited to one tenant. See the [`python-social-auth` documentation](https://python-social-auth.readthedocs.io/en/latest/backends/azuread.html) for details.

### 3. Create a secret

When viewing the newly-created app registration, click the "Add a certificate or secret" link under "Client credentials". Under the "Client secrets" tab, click the "New client secret" button.

![Add a client secret](../../media/authentication/azure_ad_add_client_secret.png)

You can optionally specify a description and select a lifetime for the secret.

![Client secret parameters](../../media/authentication/azure_ad_client_secret.png)

Once finished, make note of the secret value (not the secret ID); this will be used when configuring NetBox.

![Client secret parameters](../../media/authentication/azure_ad_client_secret_created.png)

## NetBox Configuration

### 1. Enter configuration parameters

Enter the following configuration parameters in `configuration.py`, substituting your own values:

```python
REMOTE_AUTH_BACKEND = 'social_core.backends.azuread_tenant.AzureADTenantOAuth2'
SOCIAL_AUTH_AZUREAD_TENANT_OAUTH2_KEY = '{APPLICATION_ID}'
SOCIAL_AUTH_AZUREAD_TENANT_OAUTH2_SECRET = '{SECRET_VALUE}'
SOCIAL_AUTH_AZUREAD_TENANT_OAUTH2_TENANT_ID = '{TENANT_ID}'
```

For a multitenant app registration, use the `AzureADOAuth2` backend instead. It takes no tenant ID:

```python
REMOTE_AUTH_BACKEND = 'social_core.backends.azuread.AzureADOAuth2'
SOCIAL_AUTH_AZUREAD_OAUTH2_KEY = '{APPLICATION_ID}'
SOCIAL_AUTH_AZUREAD_OAUTH2_SECRET = '{SECRET_VALUE}'
```

!!! warning "Switching an existing installation"
    If NetBox already signs users in with the `AzureADOAuth2` backend, switching to `AzureADTenantOAuth2` changes both the provider name and the claim that identifies each user (`sub` instead of `upn`). NetBox can't match existing users to their accounts, so each user gets a new account on their next login, without the groups and permissions of the old one. Reassign those to the new accounts after the switch, and then delete the old accounts.

The Entra ID backends use [PKCE](https://learn.microsoft.com/en-us/entra/identity-platform/v2-oauth2-auth-code-flow) by default. To disable it, set `SOCIAL_AUTH_AZUREAD_OAUTH2_USE_PKCE = False` (or the equivalent setting for the backend in use, such as `SOCIAL_AUTH_AZUREAD_TENANT_OAUTH2_USE_PKCE`).

#### Restricting logins by email address or domain

To allow only certain email addresses or domains to log in, set the backend's `WHITELISTED_EMAILS` or `WHITELISTED_DOMAINS` setting. When the backend accepts accounts from any tenant (`AzureADOAuth2`, or a tenant backend whose `TENANT_ID` isn't a tenant GUID), you must also list the tenants trusted to assert those addresses, by their directory (tenant) IDs. Any Entra ID tenant can claim an email address in any domain, so without this setting, every login fails with a configuration error. A login from a tenant that isn't listed is refused.

```python
SOCIAL_AUTH_AZUREAD_OAUTH2_WHITELISTED_DOMAINS = ['example.com']
SOCIAL_AUTH_AZUREAD_OAUTH2_EMAIL_TENANT_IDS = ['{TENANT_ID}']
```

These settings can also be set globally (e.g. `SOCIAL_AUTH_WHITELISTED_DOMAINS`), and apply to every backend that doesn't set its own. A global allowlist therefore also requires `EMAIL_TENANT_IDS` for these backends, which can likewise be set globally as `SOCIAL_AUTH_EMAIL_TENANT_IDS`.

A tenant backend with `TENANT_ID` set to a tenant GUID only accepts accounts from that tenant, so it doesn't need this setting.

### 2. Restart NetBox

Restart the NetBox services so that the new configuration takes effect. This is typically done with the command below:

```no-highlight
sudo systemctl restart netbox
```

## Testing

Log out of NetBox if already authenticated, and click the "Log In" button at top right. You should see the normal login form as well as an option to authenticate using Azure AD. Click that link.

![NetBox Azure AD login form](../../media/authentication/netbox_azure_ad_login.png)

You should be redirected to Microsoft's authentication portal. Enter the username/email and password of your test account to continue. You may also be prompted to grant this application access to your account.

![NetBox Azure AD login form](../../media/authentication/azure_ad_login_portal.png)

If successful, you will be redirected back to the NetBox UI, and will be logged in as the AD user. You can verify this by navigating to your profile (using the button at top right).

This user account has been replicated locally to NetBox, and can now be assigned groups and permissions.

## Troubleshooting

### Redirect URI does not Match

Azure requires that the authenticating client request a redirect URI that matches what you've configured for the app in step two. This URI **must** begin with `https://` (unless using `localhost` for the domain).

If Azure complains that the requested URI starts with `http://` (not HTTPS), it's likely that your HTTP server is misconfigured or sitting behind a load balancer, so NetBox is not aware that HTTPS is being use. To force the use of an HTTPS redirect URI, set `SOCIAL_AUTH_REDIRECT_IS_HTTPS = True` in `configuration.py` per the [python-social-auth docs](https://python-social-auth.readthedocs.io/en/latest/configuration/settings.html#processing-redirects-and-urlopen).

### Not Logged in After Authenticating

If you are redirected to the NetBox UI after authenticating successfully, but are _not_ logged in, double-check the configured backend and app registration. A single-tenant app registration requires the `azuread_tenant.AzureADTenantOAuth2` backend with `TENANT_ID` set to the directory (tenant) ID. A multitenant registration requires the `azuread.AzureADOAuth2` backend. The redirect URI must end with the name of the backend in use (`azuread-tenant-oauth2` or `azuread-oauth2`).
