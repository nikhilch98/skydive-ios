// Only the active paired screenshot session may consume a launch request.
// No caller-supplied bundle IDs, arguments, environment, or process controls.
mod quick_launch {
    use std::sync::Mutex;
    use std::time::{Duration, Instant};

    use tokio::sync::Notify;
    static WAKE: Notify = Notify::const_new();

    struct Request {
        picked: Option<Instant>,
        finished: Option<Instant>,
        id: u64,
        bundle: &'static str,
        created: Instant,
        status: i32,
    }
    static SLOT: Mutex<(bool, u64, Option<Request>)> = Mutex::new((false, 0, None));

    pub(super) struct Owner;
    impl Owner {
        pub(super) fn register() -> Option<Self> {
            let mut slot = SLOT.lock().ok()?;
            if slot.0 { return None; }
            slot.0 = true;
            Some(Self)
        }

        pub(super) fn next(&self) -> Option<(u64, &'static str)> {
            let mut slot = SLOT.lock().ok()?;
            let r = slot.2.as_mut()?;
            if r.status != 0 { return None; }
            if r.created.elapsed() > Duration::from_millis(1200) {
                r.status = -1;
                return None;
            }
            r.picked = Some(Instant::now());
            r.status = 2;
            Some((r.id, r.bundle))
        }
    }
    impl Drop for Owner {
        fn drop(&mut self) {
            if let Ok(mut slot) = SLOT.lock() {
                slot.0 = false;
                slot.2 = None;
            }
        }
    }

    /// Start a fixed launch, returning zero when no session can accept it.
    #[unsafe(no_mangle)]
    pub extern "C" fn skydive_launch_begin(target: u32) -> u64 {
        let bundle = match target {
            1 => "com.apple.mobiletimer",
            2 => "com.spotify.client",
            3 => "com.apple.Maps",
            4 => "com.apple.Preferences",
            5 => "com.apple.mobilesafari",
            6 => "com.apple.mobilecal",
            7 => "com.apple.reminders",
            8 => "com.apple.MobileAddressBook",
            9 => "com.apple.MobileSMS",
            10 => "com.apple.DocumentsApp",
            11 => "com.apple.mobileslideshow",
            12 => "com.apple.mobilemail",
            13 => "com.apple.mobilenotes",
            14 => "com.apple.shortcuts",
            15 => "com.apple.camera",
            16 => "bundl.swiggy",
            17 => "com.zomato.zomato",
            18 => "net.whatsapp.WhatsApp",
            19 => "com.google.ios.youtube",
            20 => "com.google.Gmail",
            21 => "com.ubercab.UberClient",
            22 => "com.google.chrome.ios",
            23 => "com.tinyspeck.chatlyio",
            24 => "com.skydive.workbench",
            25 => "com.grofers.consumer",
            26 => "com.zeptonow.customer",
            27 => "bundl.instamart",
            28 => "com.google.Maps",
            29 => "com.amazon.AmazonIN",
            30 => "com.appflipkart.flipkart",
            31 => "com.google.calendar",
            32 => "notion.id",
            33 => "com.linear.ios",
            34 => "com.apple.weather",
            35 => "ph.telegra.Telegraph",
            36 => "com.Splitwise.SplitwiseMobile",
            37 => "com.github.stormbreaker.prod",
            38 => "com.burbn.instagram",
            39 => "bike.rapido.customer",
            40 => "olacabs.OlaCabs",
            41 => "in.juspay.nammayatri",
            42 => "BookMyShow.com",
            43 => "in.theporter.customerapp",
            44 => "com.one97.paytm",
            _ => return 0,
        };
        let Ok(mut slot) = SLOT.lock() else { return 0 };
        if !slot.0 || slot.2.is_some() { return 0; }
        slot.1 = slot.1.wrapping_add(1).max(1);
        slot.2 = Some(Request { id: slot.1, bundle, created: Instant::now(), status: 0, picked: None, finished: None });
        WAKE.notify_one();
        slot.1
    }

    /// Zero pending, one accepted, negative unavailable/connection/rejection/timeout.
    #[unsafe(no_mangle)]
    pub extern "C" fn skydive_launch_poll(id: u64, clear: bool) -> i32 {
        let Ok(mut slot) = SLOT.lock() else { return -1 };
        let Some(r) = slot.2.as_ref().filter(|r| r.id == id) else { return -1 };
        let status = r.status;
        if clear { slot.2 = None; }
        if status == 2 { 0 } else { status }
    }

    pub(super) fn finish(id: u64, status: i32) {
        if let Ok(mut slot) = SLOT.lock() {
            if let Some(r) = slot.2.as_mut().filter(|r| r.id == id) {
                r.finished = Some(Instant::now());
                r.status = status;
            }
        }
    }

    /// Only advertise the app service when this phone exposes it.
    #[unsafe(no_mangle)]
    pub extern "C" fn skydive_launch_available() -> bool {
        SLOT.lock().is_ok_and(|slot| slot.0)
    }

    /// Monotonic queue or service time. No app identifiers are recorded.
    #[unsafe(no_mangle)]
    pub extern "C" fn skydive_launch_ms(id: u64, service: bool) -> i32 {
        let Ok(slot) = SLOT.lock() else { return -1 };
        let Some(r) = slot.2.as_ref().filter(|r| r.id == id) else { return -1 };
        let Some(picked) = r.picked else { return -1 };
        let elapsed = if service {
            r.finished.unwrap_or_else(Instant::now).duration_since(picked)
        } else { picked.duration_since(r.created) };
        elapsed.as_millis().min(i32::MAX as u128) as i32
    }

    pub(super) async fn serve(mut adapter: super::tcp::handle::AdapterHandle,
                              mut handshake: super::RsdHandshake) {
        use idevice::{RsdService, core_device::AppServiceClient};
        use tokio::time::timeout;
        if super::require_prepared_service(&handshake, &AppServiceClient::rsd_service_name()).is_err() {
            return std::future::pending().await;
        }
        let Some(owner) = Owner::register() else { return std::future::pending().await };
        let mut client = None;
        loop {
            // Prewarm when first polled. Never replay a possibly delivered
            // command. Discard an interrupted XPC stream before the next use.
            if client.is_none() {
                client = timeout(Duration::from_millis(850),
                    AppServiceClient::connect_rsd(&mut adapter, &mut handshake)).await.ok().and_then(Result::ok);
            }
            WAKE.notified().await;
            let Some((id, bundle)) = owner.next() else { continue };
            let Some(active) = client.as_mut() else {
                finish(id, -2);
                continue;
            };
            let result = timeout(Duration::from_millis(2500),
                active.launch_application(bundle, &[], false, false, None, None, None)).await;
            let status = match result {
                Ok(Ok(_)) => 1,
                Ok(Err(_)) => -3,
                Err(_) => -4,
            };
            if status != 1 { client = None; }
            finish(id, status);
        }
    }

    #[cfg(test)]
    #[test]
    fn scoped_requests() {
        assert_eq!(skydive_launch_begin(1), 0);
        let owner = Owner::register().unwrap();
        assert!(Owner::register().is_none());
        assert!(skydive_launch_available());
        let rt = tokio::runtime::Builder::new_current_thread().enable_time().build().unwrap();
        rt.block_on(async {
            let id = skydive_launch_begin(3);
            tokio::time::timeout(Duration::from_millis(50), WAKE.notified()).await.unwrap();
            assert_eq!(owner.next(), Some((id, "com.apple.Maps")));
            finish(id, 1);
            assert!(skydive_launch_ms(id, false) >= 0 && skydive_launch_ms(id, true) >= 0);
            skydive_launch_poll(id, true);
        });
        assert_eq!(skydive_launch_begin(99), 0);
        let first = skydive_launch_begin(1);
        assert_ne!(first, 0);
        assert_eq!(skydive_launch_begin(2), 0);
        assert_eq!(owner.next(), Some((first, "com.apple.mobiletimer")));
        assert_eq!(owner.next(), None);
        skydive_launch_poll(first, true);
        let second = skydive_launch_begin(2);
        finish(first, 1);
        assert_eq!(skydive_launch_poll(second, false), 0);
        assert_eq!(owner.next(), Some((second, "com.spotify.client")));
        finish(second, 1);
        assert_eq!(skydive_launch_poll(second, false), 1);
        drop(owner);
        assert!(!skydive_launch_available());
        assert_eq!(skydive_launch_poll(second, false), -1);
    }
}
