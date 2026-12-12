window.AMBULINK_MAP = (function () {
  function createMap(elementId, center = [12.956, 77.624], zoom = 13) {
    const map = L.map(elementId, { zoomControl: true }).setView(center, zoom);

    const osmLayer = L.tileLayer("https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png", {
      attribution: "&copy; OpenStreetMap contributors | AMBULINK Bengaluru Demo",
      maxZoom: 19,
    });
    osmLayer.addTo(map);

    const layers = {
      routes: L.layerGroup().addTo(map),
      junctions: L.layerGroup().addTo(map),
      hospitals: L.layerGroup().addTo(map),
      pickups: L.layerGroup().addTo(map),
      draftPickup: L.layerGroup().addTo(map),
      ambulances: L.layerGroup().addTo(map),
    };
    const junctionMarkers = {};

    function ambulanceIcon(vehicleNumber, onEmergency) {
      const bg = onEmergency ? "#dc2626" : "#0f172a";
      const ring = onEmergency ? "box-shadow: 0 0 0 4px rgba(220,38,38,0.22);" : "box-shadow: 0 1px 4px rgba(15,23,42,0.18);";
      return L.divIcon({
        className: "custom-amb-icon",
        html: `<div style="display:inline-flex;align-items:center;gap:4px;width:max-content;transform:translate(-50%,-50%);background:${bg};color:#fff;padding:3px 8px;border-radius:999px;font-family:'JetBrains Mono',monospace;font-size:10px;font-weight:600;border:1.5px solid #fff;white-space:nowrap;${ring}">🚑 ${vehicleNumber}</div>`,
        iconSize: [0, 0],
        iconAnchor: [0, 0],
      });
    }

    function hospitalIcon(name) {
      const cleanName = name.split("(")[0].replace(/\bDemo\b/gi, "").replace(/\s+/g, " ").trim();
      return L.divIcon({
        className: "custom-hosp-icon",
        html: `<div style="display:inline-flex;align-items:center;gap:4px;width:max-content;transform:translate(-50%,-50%);background:#ffffff;color:#1d4ed8;padding:3px 8px;border-radius:6px;font-size:10px;font-weight:600;border:1.5px solid #2563eb;white-space:nowrap;box-shadow:0 1px 4px rgba(15,23,42,0.12);">🏥 ${cleanName}</div>`,
        iconSize: [0, 0],
        iconAnchor: [0, 0],
      });
    }

    function pickupIcon(label) {
      return L.divIcon({
        className: "custom-pickup-icon",
        html: `<div style="display:inline-flex;align-items:center;gap:4px;width:max-content;transform:translate(-50%,-50%);background:#fef3c7;color:#92400e;padding:3px 8px;border-radius:999px;font-size:10px;font-weight:600;border:1.5px solid #d97706;white-space:nowrap;box-shadow:0 1px 4px rgba(15,23,42,0.14);">📍 ${label}</div>`,
        iconSize: [0, 0],
        iconAnchor: [0, 0],
      });
    }

    function junctionIcon(j) {
      const stateColors = {
        NORMAL: "#64748b",
        STANDBY: "#0284c7",
        PREPARING: "#d97706",
        CLEARANCE: "#dc2626",
        PRIORITY_GREEN: "#059669",
        COMPLETED: "#7c3aed",
        RECOVERING: "#ea580c",
      };
      const congRing = {
        LOW: "#22c55e",
        MEDIUM: "#eab308",
        HIGH: "#f97316",
        SEVERE: "#ef4444",
      };
      const bg = stateColors[j.signal_state] || "#64748b";
      const ring = congRing[j.congestion_level] || "#94a3b8";
      return L.divIcon({
        className: "custom-jnc-icon",
        html: `<div style="width:15px;height:15px;border-radius:50%;background:${bg};border:2.5px solid ${ring};"></div>`,
        iconSize: [15, 15],
        iconAnchor: [7.5, 7.5],
      });
    }

    function renderHospitals(hospitals) {
      layers.hospitals.clearLayers();
      (hospitals || []).forEach((h) => {
        L.marker([h.lat, h.lng], { icon: hospitalIcon(h.name) })
          .bindPopup(
            `<strong>${h.name}</strong><br><small>${h.address}</small><br>Available ER Beds (Demo): <b>${h.emergency_beds_available}</b><br>Incoming: <b>${h.incoming_count || 0}</b>`
          )
          .addTo(layers.hospitals);
      });
    }

    function renderJunctions(junctions, onJunctionClick = null) {
      layers.junctions.clearLayers();
      Object.keys(junctionMarkers).forEach((k) => delete junctionMarkers[k]);
      (junctions || []).forEach((j) => {
        if (j.congestion_level === "HIGH" || j.congestion_level === "SEVERE") {
          L.circle([j.lat, j.lng], {
            radius: 170,
            color: j.congestion_level === "SEVERE" ? "#dc2626" : "#ea580c",
            fillOpacity: 0.14,
            weight: 1.5,
          }).addTo(layers.junctions);
        }
        const marker = L.marker([j.lat, j.lng], { icon: junctionIcon(j) })
          .bindPopup(
            `<strong>${j.name}</strong> (${j.code})<br>` +
              `<small class="text-muted">${j.road_axis_ns} &times; ${j.road_axis_ew}</small><br>` +
              `Virtual Signal: <b>${j.signal_state}</b><br>` +
              `Congestion (Sim): <b>${j.congestion_level}</b><br>` +
              (j.active_ambulance_number ? `Priority For: <b>${j.active_ambulance_number}</b> (${j.active_approach_direction})<br>` : "") +
              (j.predicted_eta_seconds ? `Predicted ETA: <b>${Math.round(j.predicted_eta_seconds)}s</b>` : "")
          )
          .addTo(layers.junctions);
        if (typeof onJunctionClick === "function") {
          marker.on("click", () => onJunctionClick(j));
        }
        junctionMarkers[j.id] = marker;
      });
    }

    function focusJunction(junctionId) {
      const m = junctionMarkers[junctionId];
      if (!m) return;
      map.setView(m.getLatLng(), Math.max(map.getZoom(), 14), { animate: true });
      m.openPopup();
    }

    function renderAmbulances(ambulances) {
      layers.ambulances.clearLayers();
      const placed = [];
      (ambulances || []).forEach((a) => {
        let lat = Number(a.current_lat);
        let lng = Number(a.current_lng);
        // Offset co-located ambulances slightly so stacked markers remain visible
        const nearbyCount = placed.filter(
          (p) => Math.abs(p.lat - lat) < 0.0004 && Math.abs(p.lng - lng) < 0.0004
        ).length;
        if (nearbyCount > 0) {
          const angle = nearbyCount * (Math.PI / 2.5);
          lat += Math.sin(angle) * 0.0012;
          lng += Math.cos(angle) * 0.0014;
        }
        placed.push({ lat, lng });

        L.marker([lat, lng], {
          icon: ambulanceIcon(a.vehicle_number, a.status === "ON_EMERGENCY"),
          zIndexOffset: a.status === "ON_EMERGENCY" ? 1000 : 500,
        })
          .bindPopup(
            `<strong>${a.vehicle_number}</strong> (${a.driver_name})<br>` +
              `Phone: <b>${a.phone}</b><br>` +
              `Status: <b>${a.status}</b><br>Speed: <b>${a.speed_kmph} km/h</b><br>GPS Mode: <b>${a.gps_mode}</b>`
          )
          .addTo(layers.ambulances);
      });
    }

    function renderCorridors(emergencies, previewRoutes = []) {
      layers.routes.clearLayers();
      layers.pickups.clearLayers();

      (previewRoutes || []).forEach((r) => {
        const coords = (r.geojson?.coordinates || []).map((c) => [c[1], c[0]]);
        if (coords.length < 2) return;
        L.polyline(coords, {
          color: r.is_recommended ? "#059669" : "#64748b",
          weight: r.is_recommended ? 5 : 3.5,
          dashArray: r.is_recommended ? null : "7, 7",
          opacity: r.is_recommended ? 0.92 : 0.6,
        })
          .bindPopup(`<b>${r.name}</b><br>Score: ${r.score} | ${(r.distance_meters / 1000).toFixed(2)} km`)
          .addTo(layers.routes);

        if (r.is_recommended && Array.isArray(r.trip_waypoints)) {
          const pWp = r.trip_waypoints.find((w) => w.role === "PATIENT_PICKUP");
          if (pWp && pWp.lat != null && pWp.lng != null) {
            layers.draftPickup.clearLayers();
            L.marker([pWp.lat, pWp.lng], { icon: pickupIcon(pWp.label || "Patient Pickup"), zIndexOffset: 700 })
              .bindPopup(`<strong>Patient Pickup</strong><br>${pWp.label || ""}`)
              .addTo(layers.pickups);
          }
        }
      });

      (emergencies || []).forEach((emg) => {
        const wps = emg.trip_waypoints || [];
        const pWp = wps.find((w) => w.role === "PATIENT_PICKUP");
        if (pWp && pWp.lat != null && pWp.lng != null) {
          layers.draftPickup.clearLayers();
          L.marker([pWp.lat, pWp.lng], { icon: pickupIcon(pWp.label || "Patient Pickup"), zIndexOffset: 700 })
            .bindPopup(`<strong>Patient Pickup (${emg.emergency_code})</strong><br>${pWp.label || ""}`)
            .addTo(layers.pickups);
        }
        const geo = emg.route_geojson_obj || (typeof emg.route_geojson === "string" ? JSON.parse(emg.route_geojson) : null);
        if (!geo || !geo.coordinates) return;
        const allPts = geo.coordinates.map((c) => [c[1], c[0]]);
        const pIdx = Math.min(allPts.length - 1, emg.progress_index || 0);

        if (pIdx > 0) {
          L.polyline(allPts.slice(0, pIdx + 1), {
            color: "#6366f1",
            weight: 4.5,
            opacity: 0.65,
          })
            .bindPopup(`Completed Corridor Segment (${emg.emergency_code})`)
            .addTo(layers.routes);
        }

        const upcoming = allPts.slice(pIdx);
        if (upcoming.length >= 2) {
          L.polyline(upcoming, {
            color: "#34d399",
            weight: 10,
            opacity: 0.25,
          }).addTo(layers.routes);

          L.polyline(upcoming, {
            color: "#059669",
            weight: 4.5,
            opacity: 0.95,
          })
            .bindPopup(
              `<strong>VIRTUAL EMERGENCY CORRIDOR</strong><br>${emg.emergency_code} (${emg.vehicle_number})<br>${emg.selected_route_name}`
            )
            .addTo(layers.routes);
        }

        (emg.alternative_routes || []).slice(0, 2).forEach((alt) => {
          const pts = (alt.geojson?.coordinates || []).map((c) => [c[1], c[0]]);
          if (pts.length >= 2) {
            L.polyline(pts, {
              color: "#94a3b8",
              weight: 2.5,
              dashArray: "6, 8",
              opacity: 0.55,
            }).addTo(layers.routes);
          }
        });
      });
    }

    function setDraftPickup(lat, lng, label = "Patient Pickup", panToPin = false) {
      layers.draftPickup.clearLayers();
      if (!Number.isFinite(lat) || !Number.isFinite(lng)) return;
      const safeLabel = (label || "Patient Pickup").trim() || "Patient Pickup";
      L.marker([lat, lng], { icon: pickupIcon(safeLabel), zIndexOffset: 750 })
        .bindPopup(`<strong>Patient Pickup</strong><br>${safeLabel}`)
        .addTo(layers.draftPickup);
      if (panToPin) {
        map.panTo([lat, lng], { animate: true });
      }
    }

    function fitToRoutesOrMarkers(coordsList) {
      if (!coordsList || coordsList.length === 0) return;
      try {
        map.fitBounds(L.latLngBounds(coordsList), { padding: [35, 35], maxZoom: 15 });
      } catch (e) {}
    }

    return {
      map,
      renderHospitals,
      renderJunctions,
      renderAmbulances,
      renderCorridors,
      setDraftPickup,
      fitToRoutesOrMarkers,
      focusJunction,
    };
  }

  return { createMap };
})();
