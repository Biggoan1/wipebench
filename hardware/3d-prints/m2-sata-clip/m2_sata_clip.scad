// Tool-free M.2 2280 retainer clips for blue "SATA III to M.2 (NGFF) SSD Adapter Rev:02"
// v2 (2026-12-27): Fixed Y-axis handedness (M.2 on +Y side, Rev:02 on Y=0 side) + updated
//                  calipered PCB width to 43.26 mm (slot 43.90 mm, slot height 1.95 mm).
//
// Two options in one parametric file (both 100% support-free on Bambu P1S, 0.4 mm nozzle, 0.2 mm layers):
//   1. Swivel Latch (Photo 2 style):
//        part="swivel_cradle"  -> slides onto right end of blue PCB and stays on
//        part="swivel_latch"   -> snaps into cradle bore once; flick ~90 deg to lock/unlock M.2
//   2. Slide-Over Clip (1-piece, zero assembly):
//        part="slide_over"     -> push M.2 flat, slide clip onto right end of PCB to clamp
//   Preview assemblies (for inspection PNGs, not for printing):
//        part="preview_swivel_locked"
//        part="preview_swivel_open"
//        part="preview_slide_over"
//
// Right-handed 3D coordinate convention (looking down at component top side, +Z toward viewer):
//   -X         : SATA connector end (PCB extends from X = -90 .. 0)
//   X = 0      : right edge of blue PCB (clip tail extends toward +X)
//   Y = 0      : bottom edge of blue PCB (Rev:02 silkscreen + M3 hole side)
//   Y = pcb_w  : top edge of blue PCB (M.2 2280 SSD occupies Y = pcb_w - 22.0 .. pcb_w)
//   Z = 0      : bottom face of blue PCB (PCB top at Z = pcb_t, M.2 top at Z = stack_h)

part = "preview_slide_over";
$fn = 64;

// --- Measured hardware dimensions (calipered by John 2026-12-27) ---
pcb_w         = 43.26;  // Blue PCB width (calipered: 43.26 mm)
pcb_t         = 1.60;   // Blue PCB thickness (standard FR-4)
stack_h       = 4.58;   // Bottom of blue PCB to TOP of M.2 PCB (calipered: 4.58 mm)
m2_w          = 22.0;   // Standard M.2 width
m2_t          = 0.80;   // Standard M.2 PCB thickness
m2_notch_x    = -3.0;   // 80MM standoff center X from PCB right edge
m2_notch_y    = pcb_w - 11.0; // 32.26 mm from Rev:02 bottom edge (11.0 mm from M.2 top edge)
m3_hole_x     = -6.0;   // Bottom-right M3 mounting hole X from right edge
m3_hole_y     = 5.8;    // Bottom-right M3 mounting hole Y from Rev:02 bottom edge

// --- Print clearances (tuned for Bambu P1S, 0.4 mm nozzle, 0.2 mm layers) ---
pcb_w_clr     = 0.64;   // Total width clearance (slot = 43.90 mm for 43.26 mm PCB -> smooth slide-on!)
pcb_t_clr     = 0.35;   // Slot height clearance (slot = 1.95 mm for 1.60 mm PCB)
floor_t       = 2.20;   // Floor thickness under PCB (clears ~1.5 mm standoff bottom nut)
wall_t        = 2.40;   // Outer side wall thickness
cradle_len    = 15.0;   // How far swivel cradle slides onto blue PCB (-X)
slide_len     = 13.0;   // How far 1-piece slide-over clip slides onto blue PCB (-X)

// --- Swivel latch parameters ---
pivot_x       = 4.60;   // Pivot center X past right edge of blue PCB
pivot_y       = m2_notch_y; // Aligned with M.2 2280 notch center (Y = 32.26 mm)
tail_end_x    = 11.0;   // Right outer edge of tail block
bore_d        = 6.20;   // Vertical pivot bore in cradle
pocket_d      = 8.40;   // Recessed bottom pocket for snap-barbs
pocket_h      = 1.70;   // Pocket depth from bottom of floor
shaft_d       = 5.70;   // Latch shaft OD (0.25 mm radial clearance in 6.20 mm bore)
barb_r_extra  = 0.50;   // Snap-barb radial flare per side (total barb OD = 6.70 mm)
split_w       = 1.50;   // Center split slot width in shaft
cam_t         = 2.60;   // Thickness of cam head + thumb tab
cam_reach     = 10.0;   // Reach from pivot_x toward -X (4.6 - 10.0 = -5.4 mm -> 2.4 mm over M.2 pad)
cam_preload   = 0.12;   // Gentle clamping preload on M.2 top face

// Derived
slot_w = pcb_w + pcb_w_clr; // 43.90 mm
slot_h = pcb_t + pcb_t_clr; // 1.95 mm
// PCB sits centered in slot_w with half clearance on each side; align Y=0..slot_w with pcb_y_off
pcb_y_off = pcb_w_clr / 2;  // 0.32 mm nominal centering offset
notch_y = m2_notch_y + pcb_y_off; // 32.58 mm in slot coords
m3_y    = m3_hole_y + pcb_y_off;  // 6.12 mm in slot coords
tail_top_z = stack_h - 0.03;      // 4.55 mm: latch rides right over 4.58 mm M.2 top

// ============================================================================
// UTILITY MODULES
// ============================================================================

module rrect2d(x0, y0, x1, y1, r=1.0) {
    hull() {
        translate([x0+r, y0+r]) circle(r=r);
        translate([x1-r, y0+r]) circle(r=r);
        translate([x0+r, y1-r]) circle(r=r);
        translate([x1-r, y1-r]) circle(r=r);
    }
}

// ============================================================================
// DESIGN 1A: SWIVEL CRADLE (slides onto blue PCB right end, stays on)
// ============================================================================
module swivel_cradle_asm() {
    y_min = -wall_t;
    y_max = slot_w + wall_t;
    end_w = 2.4;
    tail_y0 = notch_y - 8.5; // ~24.1 mm (empty blue PCB side)
    tail_y1 = notch_y + 8.0; // ~40.6 mm (M.2 side)
    layer_h = 0.20;

    difference() {
        union() {
            // 1. Main floor under PCB + end backbone
            translate([0, 0, -floor_t])
                linear_extrude(floor_t)
                    rrect2d(-cradle_len, y_min, end_w, y_max, r=1.2);

            // 2. End backbone wall behind blue PCB right edge (X = 0 .. end_w)
            translate([0, 0, 0])
                linear_extrude(3.4)
                    rrect2d(0, y_min, end_w, y_max, r=0.8);

            // 3. Tail pivot block extending to +X around M.2 notch Y (Z = -floor_t .. tail_top_z)
            translate([0, 0, -floor_t])
                linear_extrude(floor_t + tail_top_z)
                    rrect2d(0, tail_y0, tail_end_x, tail_y1, r=2.0);

            // 4. Rotation stop post sitting cleanly on top of tail block (+Y / M.2-top side, ZERO overhang!)
            // Stops clamping tongue dead-center at LOCKED = 0 deg; clears open thumb tab at +95 deg CCW
            translate([0, 0, tail_top_z - 0.1])
                linear_extrude(cam_t - 0.2)
                    rrect2d(0.0, notch_y + 3.1, 1.5, notch_y + 6.6, r=0.6);

            // 5. Rev:02 bottom-edge outer wall + upper PCB-retention C-lip (Y = -wall_t .. 3.4, clears M3 hole at Y=4.3..7.9!)
            translate([-cradle_len, y_min, 0])
                cube([cradle_len + end_w, wall_t, 3.5]);
            translate([-cradle_len, y_min, slot_h])
                cube([cradle_len + end_w, wall_t + 3.4, 3.5 - slot_h]);

            // Gentle compliant friction bump inside Rev:02 bottom-edge wall (protrudes 0.45 mm into 0.64 mm clearance)
            translate([-8.5, 0.45, 0.2])
                linear_extrude(pcb_t - 0.1)
                    hull() {
                        translate([-2.5, -0.45]) circle(r=0.3);
                        translate([ 2.5, -0.45]) circle(r=0.3);
                        translate([ 0.0,  0.0 ]) circle(r=0.38);
                    }

            // 6. M.2 top-edge outer guide wall (Y = slot_w .. y_max, stays BELOW M.2 bottom face Z=3.78)
            translate([-cradle_len, slot_w, 0])
                cube([cradle_len + end_w, wall_t, 3.3]);
            // Small upper PCB-retention lip at far top-right corner ONLY (behind M.2 rear edge X = -3.0!)
            translate([-2.4, slot_w - 2.6, slot_h])
                cube([2.4 + end_w, wall_t + 2.6, 3.3 - slot_h]);
        }

        // --- CUTOUTS ---

        // A. Open relief slot in floor for 80MM standoff's bottom nut (centered at X=-3, Y=notch_y)
        translate([-cradle_len - 1, notch_y - 6.0, -floor_t - 0.5])
            cube([cradle_len + 1.5, 12.0, floor_t + 0.6]);

        // B. Optional M3 clearance hole in floor at Rev:02 bottom-right mounting hole
        translate([m3_hole_x, m3_y, -floor_t - 0.5])
            cylinder(d=4.2, h=floor_t + 1.0);

        // C. Relief slot behind Rev:02 bottom-edge friction bump so outer wall flexes smoothly
        translate([-12.5, -2.15, -floor_t - 0.2])
            cube([8.0, 0.9, floor_t + 3.9]);

        // D. Clean 45-deg lead-in bevel on underside of Rev:02 bottom-edge PCB entry lip (X = -cradle_len)
        translate([-cradle_len, y_min - 0.2, slot_h])
            rotate([0, 45, 0])
                translate([-0.6, 0, -0.6])
                    cube([1.2, wall_t + 3.8, 1.2]);

        // E. Vertical pivot bore + sequential-bridge counterbore (100% support-free!)
        translate([pivot_x, notch_y, -floor_t - 0.2])
            cylinder(d=pocket_d, h=pocket_h + 0.2);

        // Sequential bridge layer 1 (0.20 mm)
        translate([pivot_x - bore_d/2, notch_y - pocket_d/2 - 0.2, -floor_t + pocket_h - 0.01])
            cube([bore_d, pocket_d + 0.4, layer_h + 0.02]);

        // Sequential bridge layer 2 (0.20 mm)
        translate([pivot_x - bore_d/2, notch_y - bore_d/2, -floor_t + pocket_h + layer_h - 0.01])
            cube([bore_d, bore_d, layer_h + 0.02]);

        // Main cylindrical bore through rest of tail block
        translate([pivot_x, notch_y, -floor_t + pocket_h + 2*layer_h - 0.05])
            cylinder(d=bore_d, h=floor_t + tail_top_z + 1.0);

        // Tiny top chamfer on bore for smooth snap-in insertion
        translate([pivot_x, notch_y, tail_top_z - 0.45])
            cylinder(d1=bore_d, d2=bore_d + 1.0, h=0.50);
    }
}

// ============================================================================
// DESIGN 1B: SWIVEL CAM LATCH (Photo 2 style teardrop cam + thumb tab + split snap-post)
// Defined in assembly orientation (LOCKED = 0 deg, origin (0,0,0) = underside of cam at pivot)
//   - Clamping tongue points -X (over M.2 notch pad)
//   - Thumb tab curves toward +X, -Y (4 o'clock toward open Rev:02 side, matching Photo 2!)
//   - Rotates +95 deg CCW to OPEN (clamping tongue swings down into -Y empty zone!)
// Prints UPSIDE-DOWN (flat top of cam at Z=0, shaft growing up -> ZERO supports!)
// ============================================================================
module swivel_latch_local() {
    ledge_z = -(tail_top_z + floor_t - pocket_h); // -5.05 mm
    axial_play = 0.20;
    barb_seat_z = ledge_z - axial_play; // -5.25 mm
    barb_flare_h = 0.45; // 45-deg self-supporting flare
    barb_lead_h  = 0.90; // 35-deg insertion cone

    difference() {
        union() {
            // 1. Hub + curved Photo-2 thumb tab (+X, -Y = 4 o'clock)
            linear_extrude(cam_t) {
                circle(r=3.8);
                hull() {
                    translate([1.4, -0.4]) circle(r=2.8);
                    translate([6.2, -2.0]) circle(r=2.0);
                    translate([9.6, -4.4]) circle(r=1.2);
                }
            }

            // Clamping tongue (-X) with integrated underside lead-in ramp on leading (-Y) edge
            // (sweeps from -Y up onto M.2 PCB as you close latch toward +Y stop)
            hull() {
                cylinder(r=3.4, h=cam_t);
                translate([-(cam_reach - 2.6), 0, 0.55])
                    cylinder(r=2.6, h=cam_t - 0.55);
                translate([-(cam_reach - 2.6), +0.5, -cam_preload])
                    cylinder(r=2.0, h=cam_t + cam_preload);
            }

            // 2. Beefy cylindrical pivot shaft going downward (-Z)
            translate([0, 0, barb_seat_z])
                cylinder(d=shaft_d, h=-barb_seat_z + 0.2);

            // 3. Self-supporting 45-deg snap-barb flare
            translate([0, 0, barb_seat_z - barb_flare_h])
                cylinder(d1=shaft_d + 2*barb_r_extra, d2=shaft_d, h=barb_flare_h);

            // 4. Smooth insertion cone at tip of snap-post
            translate([0, 0, barb_seat_z - barb_flare_h - barb_lead_h])
                cylinder(d1=shaft_d - 0.9, d2=shaft_d + 2*barb_r_extra, h=barb_lead_h);
        }

        // A. Center split slot in shaft
        translate([-shaft_d, -split_w/2, barb_seat_z - barb_flare_h - barb_lead_h - 0.5])
            cube([2*shaft_d, split_w, (-barb_seat_z + barb_flare_h + barb_lead_h) - 0.8]);

        // B. Trim barb flats along split axis so barbs only engage on the two flexing jaws (+/- Y)
        for (sx = [-1, 1]) {
            translate([sx * (shaft_d/2 + 0.05) + (sx < 0 ? -2.0 : 0), -shaft_d, barb_seat_z - barb_flare_h - barb_lead_h - 0.5])
                cube([2.0, 2*shaft_d, barb_flare_h + barb_lead_h + 0.55]);
        }

        // C. Subtle thumb grip dimple on top of thumb tab
        translate([6.0, -2.1, cam_t - 0.4])
            cylinder(d1=2.2, d2=2.8, h=0.45);
    }
}

module swivel_latch_asm(angle=0) {
    translate([pivot_x, notch_y, tail_top_z])
        rotate([0, 0, angle])
            swivel_latch_local();
}

// ============================================================================
// DESIGN 2: 1-PIECE SLIDE-OVER CLIP (prints standing upright on X=+3.0 back face, zero supports!)
// ============================================================================
module slide_over_asm() {
    y_min = -wall_t;
    y_max = slot_w + wall_t;
    back_x = 3.0;        // Flat right end-wall (this face goes flat onto the build plate!)
    tongue_w = 7.6;      // Width of upper M.2 clamping tongue (centered at Y = notch_y = 32.58 mm!)
    tongue_t = 2.0;      // Stiffness thickness of cantilever clamping tongue
    tongue_tip_x = -5.6; // Overlaps M.2 copper notch pad by 2.6 mm (clear of caps at -7.0 mm)
    top_z = stack_h + tongue_t; // ~6.58 mm

    difference() {
        union() {
            // 1. Flat right end-wall / backbone (X = 0 .. back_x)
            translate([0, y_min, -floor_t])
                cube([back_x, y_max - y_min, floor_t + 3.5]);

            // Taller section of end-wall behind M.2 notch (+Y side) to support clamping tongue
            translate([0, notch_y - tongue_w/2 - 1.5, -floor_t])
                cube([back_x, tongue_w + 3.0, floor_t + top_z]);

            // Small finger-grip wings at back corners for easy slide-on / pull-off
            for (yg = [y_min - 1.8, y_max]) {
                translate([0.6, yg, -floor_t])
                    cube([back_x - 0.6, 1.8, floor_t + 3.5]);
            }

            // 2. Bottom floor under PCB
            translate([-slide_len, y_min, -floor_t])
                cube([slide_len + back_x, y_max - y_min, floor_t]);

            // 3. Rev:02 bottom-edge outer wall + upper PCB C-lip (Y = -wall_t .. 3.4, clears M3 hole!)
            translate([-slide_len, y_min, 0])
                cube([slide_len + back_x, wall_t, 3.5]);
            translate([-slide_len, y_min, slot_h])
                cube([slide_len + back_x, wall_t + 3.4, 3.5 - slot_h]);

            // Gentle compliant friction bump inside Rev:02 bottom-edge wall
            translate([-7.0, 0.45, 0.2])
                linear_extrude(pcb_t - 0.1)
                    hull() {
                        translate([-2.2, -0.45]) circle(r=0.3);
                        translate([ 2.2, -0.45]) circle(r=0.3);
                        translate([ 0.0,  0.0 ]) circle(r=0.38);
                    }

            // 4. M.2 top-edge outer guide wall (stays below M.2 bottom face Z=3.78)
            translate([-slide_len, slot_w, 0])
                cube([slide_len + back_x, wall_t, 3.3]);
            // Small M.2 top-right corner retention lip ONLY behind M.2 rear edge (X = -2.4 .. back_x)
            translate([-2.4, slot_w - 2.6, slot_h])
                cube([2.4 + back_x, wall_t + 2.6, 3.3 - slot_h]);

            // 5. Monolithic upper compliant M.2 clamping tongue (centered at Y = notch_y on the M.2 side!)
            translate([0, notch_y + tongue_w/2, 0])
                rotate([90, 0, 0])
                    linear_extrude(tongue_w)
                        polygon([
                            [back_x,              stack_h - 1.20], // root gusset on back wall
                            [0.0,                 stack_h - 1.20],
                            [0.0,                 stack_h - 0.20],
                            [-1.0,                stack_h + 0.15], // clears standoff top & edge
                            [tongue_tip_x + 2.4,  stack_h + 0.15],
                            [tongue_tip_x + 1.6,  stack_h - 0.14], // gentle clamping pad over M.2 copper ring
                            [tongue_tip_x + 0.3,  stack_h - 0.14],
                            [tongue_tip_x - 0.9,  stack_h + 0.85], // high smooth lead-in ramp
                            [tongue_tip_x - 0.9,  top_z - 0.40],
                            [tongue_tip_x - 0.2,  top_z],
                            [back_x,              top_z]
                        ]);
        }

        // --- CUTOUTS ---

        // A. Open relief cutout in floor for 80MM standoff's bottom nut (centered at Y = notch_y)
        translate([-slide_len - 1, notch_y - 6.0, -floor_t - 0.5])
            cube([slide_len + 1.5, 12.0, floor_t + 0.6]);

        // B. Relief slot behind Rev:02 bottom-edge friction bump
        translate([-10.5, -2.15, -floor_t - 0.2])
            cube([7.0, 0.9, floor_t + 3.9]);

        // C. Optional M3 hole clearance in floor (Rev:02 side)
        translate([m3_hole_x, m3_y, -floor_t - 0.5])
            cylinder(d=4.2, h=floor_t + 1.0);
    }
}

// ============================================================================
// MOCKUP HARDWARE (right-handed, matching real blue Rev:02 PCB in IMG_2668/2669!)
// ============================================================================
module mock_hardware() {
    translate([0, pcb_y_off, 0]) {
        // Blue Rev:02 PCB (rightmost 30 mm; Y=0 is Rev:02 bottom edge, Y=pcb_w is M.2 top edge)
        color([0.10, 0.28, 0.62, 0.88])
        difference() {
            translate([-30, 0, 0]) cube([30, pcb_w, pcb_t]);
            translate([m2_notch_x, m2_notch_y, -0.5]) cylinder(d=4.0, h=pcb_t+1);
            translate([m3_hole_x, m3_hole_y, -0.5]) cylinder(d=3.6, h=pcb_t+1);
        }
        // Metal 80MM standoff + bottom nut (on +Y / M.2 side)
        color([0.78, 0.78, 0.80]) {
            translate([m2_notch_x, m2_notch_y, pcb_t]) cylinder(d=5.5, h=stack_h - pcb_t - m2_t);
            translate([m2_notch_x, m2_notch_y, -1.4]) cylinder(d=5.5, h=1.4);
        }
        // Green M.2 2280 BOSS SSD (occupies Y = pcb_w - 22.0 .. pcb_w) + 4 black PLP capacitors
        color([0.12, 0.45, 0.22, 0.92])
        difference() {
            translate([-30, pcb_w - m2_w, stack_h - m2_t]) cube([30 + m2_notch_x, m2_w, m2_t]);
            translate([m2_notch_x, m2_notch_y, stack_h - m2_t - 0.5]) cylinder(d=3.5, h=m2_t+1);
        }
        color([0.15, 0.15, 0.15])
            for (i = [0:3])
                translate([-11.5, pcb_w - m2_w + 2.0 + i*4.8, stack_h]) cube([4.3, 3.8, 1.8]);
    }
}

// ============================================================================
// PRINT ORIENTATIONS & DISPATCH
// ============================================================================
if (part == "swivel_cradle") {
    // Prints flat bottom-down on build plate (Z = 0), zero supports
    translate([0, 0, floor_t])
        swivel_cradle_asm();
}
else if (part == "swivel_latch") {
    // Prints upside-down: flat cam top on build plate (Z = 0), split snap-post pointing straight UP!
    translate([0, 0, cam_t])
        rotate([180, 0, 0])
            swivel_latch_local();
}
else if (part == "slide_over") {
    // Prints standing upright on flat X = +3.0 back face (Z = 0), opening pointing straight UP!
    translate([0, 0, 3.0])
        rotate([0, 90, 0])
            slide_over_asm();
}
else if (part == "preview_swivel_locked") {
    mock_hardware();
    color([0.22, 0.24, 0.26]) swivel_cradle_asm();
    color([0.92, 0.55, 0.12]) swivel_latch_asm(angle=0);
}
else if (part == "preview_swivel_open") {
    mock_hardware();
    color([0.22, 0.24, 0.26]) swivel_cradle_asm();
    color([0.92, 0.55, 0.12]) swivel_latch_asm(angle=+95);
}
else if (part == "preview_slide_over") {
    mock_hardware();
    color([0.92, 0.55, 0.12]) slide_over_asm();
}
