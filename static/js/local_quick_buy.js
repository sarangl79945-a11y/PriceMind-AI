(() => {
    document.querySelectorAll("[data-location-form]").forEach((form) => {
        const button = form.querySelector("[data-geolocate]");
        const latitude = form.querySelector('input[name="customer_lat"]');
        const longitude = form.querySelector('input[name="customer_lon"]');
        const message = form.querySelector("[data-location-message]");
        if (!button || !latitude || !longitude) return;

        button.addEventListener("click", () => {
            if (!navigator.geolocation) {
                if (message) message.textContent = "Location is unavailable in this browser. Enter an area, city, or PIN code instead.";
                return;
            }
            button.disabled = true;
            if (message) message.textContent = "Waiting for your location permission…";
            navigator.geolocation.getCurrentPosition(
                (position) => {
                    latitude.value = String(position.coords.latitude);
                    longitude.value = String(position.coords.longitude);
                    const location = form.querySelector('input[name="local_location"]');
                    if (location) location.value = "";
                    const sort = form.querySelector('select[name="local_sort"]');
                    if (sort) sort.value = "distance";
                    form.requestSubmit();
                },
                () => {
                    latitude.value = "";
                    longitude.value = "";
                    button.disabled = false;
                    if (message) message.textContent = "Location permission was not granted. Search by area, city, or PIN code instead.";
                },
                { enableHighAccuracy: false, timeout: 10000, maximumAge: 300000 }
            );
        });
    });
})();
