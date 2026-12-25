# vm2api Orbit, isolated browser cookie for this path.
map $upstream_http_set_cookie $vm2api_orbit_cookie {
    default "";
    "~^kin_panel_token=;" "orbit_panel_token=; Path=/orbit/; Max-Age=0; HttpOnly; Secure; SameSite=Strict";
    "~^kin_panel_token=([^;]+);" "orbit_panel_token=$1; Path=/orbit/; Max-Age=604800; HttpOnly; Secure; SameSite=Strict";
}
