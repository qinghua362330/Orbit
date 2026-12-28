# Dedicated path to the standalone Orbit gateway. No legacy fallback.
location = /orbit {
    if ($host != panel.example.org) { return 404; }
    return 302 "https://panel.example.org/orbit/cc#/vm?platform=claude";
}
location = /orbit/ {
    if ($host != panel.example.org) { return 404; }
    return 302 "https://panel.example.org/orbit/cc#/vm?platform=claude";
}
location = /Orbit {
    if ($host != panel.example.org) { return 404; }
    return 302 "https://panel.example.org/orbit/cc#/vm?platform=claude";
}
location = /Orbit/ {
    if ($host != panel.example.org) { return 404; }
    return 302 "https://panel.example.org/orbit/cc#/vm?platform=claude";
}
location ^~ /orbit/ {
    if ($host != panel.example.org) { return 404; }
    access_log off;
    error_log /var/log/nginx/error.log crit;
    proxy_pass http://127.0.0.1:25776/;
    proxy_http_version 1.1;
    proxy_set_header Host panel.example.org;
    proxy_set_header Forwarded "";
    proxy_set_header X-Forwarded-Host "";
    proxy_set_header X-Forwarded-Port "";
    proxy_set_header X-Forwarded-Proto https;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $remote_addr;
    proxy_set_header Upgrade $http_upgrade;
    proxy_set_header Connection $connection_upgrade;
    proxy_set_header Cookie "kin_panel_token=$cookie_orbit_panel_token";
    proxy_hide_header Set-Cookie;
    add_header Set-Cookie $vm2api_orbit_cookie always;
    proxy_next_upstream off;
    proxy_read_timeout 3600s;
    proxy_send_timeout 3600s;
    proxy_connect_timeout 4s;
    proxy_buffering off;
    proxy_ignore_client_abort off;
    client_max_body_size 200m;
    client_body_buffer_size 64k;
    add_header X-Content-Type-Options nosniff always;
    add_header Referrer-Policy no-referrer always;
    add_header X-Frame-Options SAMEORIGIN always;
    add_header X-Orbit-Panel isolated-v1 always;
    # Only the dedicated API prefix streams uploads. Keep panel and WebSocket
    # routing, the accepted host and every forwarded header unchanged.
    location ^~ /orbit/v1/ {
        if ($host != panel.example.org) { return 404; }
        proxy_pass http://127.0.0.1:25776/v1/;
        proxy_request_buffering off;
    }
    # Sample when the first response headers leave this edge. Nginx clocks
    # are seconds. The upstream interval already includes streamed upload.
    proxy_hide_header X-Orbit-Edge-Timing;
    add_header X-Orbit-Edge-Timing "request_s=$request_time, upstream_s=$upstream_header_time, connect_s=$upstream_connect_time" always;
}
