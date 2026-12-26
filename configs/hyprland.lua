hl.monitor({ output = "", mode = "preferred", position = "auto", scale = 1 })

hl.config({
    general = { gaps_in = 0, gaps_out = 0, border_size = 0 },
    decoration = {
        rounding = 0,
        shadow = { enabled = false },
        blur = { enabled = false },
    },
    animations = { enabled = false },
    misc = {
        disable_hyprland_logo = true,
        disable_splash_rendering = true,
        disable_watchdog_warning = true,
        disable_xdg_env_checks = true,
        disable_hyprland_guiutils_check = true,
        disable_scale_notification = true,
        enable_anr_dialog = false,
    },
    ecosystem = { no_update_news = true, no_donation_nag = true },
    debug = { suppress_errors = true },
    xwayland = { enabled = false },
})

hl.window_rule({
    name = "profile-workload",
    match = { class = ".*" },
    float = true,
    center = true,
})
