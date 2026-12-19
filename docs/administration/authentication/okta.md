# Okta

This guide explains how to configure single sign-on (SSO) support for NetBox using [Okta](https://www.okta.com/) as an authentication backend.

## Okta Configuration

!!! tip "Okta developer account"
    Okta offers free developer accounts at <https://developer.okta.com/>.

### 1. Create a test user (optional)

Create a new user in the Okta admin portal to be used for testing. You can skip this step if you already have a suitable account created.

### 2. Create an app registration

Within the Okta administration dashboard, navigate to  **Applications > Applications**, and click the "Create App Integration" button. Select "OIDC" as the sign-in method, and "Web application" for the application type.

![Create an app registration](../../media/authentication/okta_create_app_registration.png)

On the next page, give the app integration a name (e.g. "NetBox") and specify the sign-in and sign-out URIs. These URIs should follow the formats below:

* Sign-in URI: `https://{netbox}/oauth/complete/okta-openidconnect/`
* Sign-out URI: `https://{netbox}/oauth/disconnect/okta-openidconnect/`

![Web app integration](../../media/authentication/okta_web_app_integration.png)

Under "Assignments," select the controlled access setting most appropriate for your organization. Click "Save" to complete the creation.

Once finished, note the following parameters. These will be used to configured NetBox.

* Client ID
* Client secret
* Okta domain

![Okta integration parameters](../../media/authentication/okta_integration_parameters.png)

### 3. Enable IdP-initiated login (optional)

To support IdP-initiated login (for example, clicking the NetBox application tile in the Okta dashboard), open the app you just created and configure the following under its **General** tab:

* **Login initiated by**: Select **Either Okta or App**. The default is **App Only**, and the **Initiate login URI** field below does not appear until this is changed.
* **Login flow**: Select **Redirect to app to initiate login (OIDC Compliant)**. This is the flow that sends a `GET` request carrying `iss` to the Initiate login URI.
* **Initiate login URI**: `https://{netbox}/oauth/idp-launch/okta-openidconnect/`
* **Application visibility**: Select **Display application icon to users** so the NetBox tile appears on users' Okta dashboards.

See [IdP-Initiated Login](overview.md#idp-initiated-login) in the authentication overview for how to enable this endpoint in NetBox.

## NetBox Configuration

### 1. Enter configuration parameters

Enter the following configuration parameters in `configuration.py`, substituting your own values:

```python
REMOTE_AUTH_BACKEND = 'social_core.backends.okta_openidconnect.OktaOpenIdConnect'
SOCIAL_AUTH_OKTA_OPENIDCONNECT_KEY = '{Client ID}'
SOCIAL_AUTH_OKTA_OPENIDCONNECT_SECRET = '{Client secret}'
SOCIAL_AUTH_OKTA_OPENIDCONNECT_API_URL = 'https://{Okta domain}/oauth2/'
```

If you configured the Initiate login URI in step 3 of the Okta configuration above, also enable the launch bridge, or the Okta tile will return HTTP 404:

```python
SOCIAL_AUTH_ENABLE_LAUNCH_BRIDGES = ['idp_launch']
```

!!! note "Custom authorization server"
    When `SOCIAL_AUTH_OKTA_OPENIDCONNECT_API_URL` points to a custom authorization server (for example, `https://{Okta domain}/oauth2/default`), the `iss` parameter Okta sends on an IdP-initiated launch may carry the organization domain rather than the authorization server's issuer. The launch bridge compares that value against the backend's configured issuer, so the launch fails with HTTP 400 when the two differ.

    In this scenario, add the organization domain to the issuers the bridge accepts:

    ```python
    SOCIAL_AUTH_OKTA_OPENIDCONNECT_ALLOWED_ID_TOKEN_ISSUERS = [
        'https://{Okta domain}'
    ]
    ```

    This setting is read only by the launch bridge's `iss` check. It does not affect validation of the ID token itself, which still comes from the custom authorization server. It is not required for the default Okta configuration.

### 2. Restart NetBox

Restart the NetBox services so that the new configuration takes effect. This is typically done with the command below:

```no-highlight
sudo systemctl restart netbox
```

## Testing

Log out of NetBox if already authenticated, and click the "Log In" button at top right. You should see the normal login form as well as an option to authenticate using Okta. Click that link.

![NetBox Okta login form](../../media/authentication/netbox_okta_login.png)

You should be redirected to Okta's authentication portal. Enter the username/email and password of your test account to continue. You may also be prompted to grant this application access to your account.

![Okta login portal](../../media/authentication/okta_login_portal.png)

If successful, you will be redirected back to the NetBox UI, and will be logged in as the Okta user. You can verify this by navigating to your profile (using the button at top right).

This user account has been replicated locally to NetBox, and can now be assigned groups and permissions.
