# WLAN Pi WebUI 1.21.18-1

Unmodified snapshots from [WLAN Pi WebUI 326279c](https://github.com/WLAN-Pi/wlanpi-webui/tree/326279c3e3bebe94810b23c93b3f98e96fafd107).
The Python and template files come from `wlanpi_webui/`. The site config comes
from `install/etc/nginx/wlanpi_webui.conf`. The previous site config comes from
the same path at [2b112f5](https://github.com/WLAN-Pi/wlanpi-webui/tree/2b112f5a739e4647de4f5fd48948cd16e4d07d94)
and represents a conffile retained during an upgrade. See `LICENSE` for the
upstream copyright and license.

The installer tests use the original bytes for revision checks. The TLS
integration test runs the original auth blueprint and application's session
hooks with a simulated Core PAM service and a temporary session registry.
