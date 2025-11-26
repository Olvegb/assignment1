#!/usr/bin/env python3

import rclpy
from rclpy.node import Node

import numpy as np
import cv2
from cv2 import aruco  # <-- for ArUco

from sensor_msgs.msg import CompressedImage
from geometry_msgs.msg import Twist
from aruco_opencv_msgs.msg import ArucoDetection

VERBOSE = False

# === VELG DICTIONARY SOM MATCHER MARKERENE DINE! ===
# F.eks:
# ARUCO_DICT = aruco.DICT_6X6_250
# eller:
ARUCO_DICT = aruco.DICT_ARUCO_ORIGINAL
# ARUCO_DICT = aruco.DICT_6X6_250


class ImageFeature(Node):
    def __init__(self):
        super().__init__('image_feature')

        # Publishers
        self.image_pub = self.create_publisher(
            CompressedImage,
            '/output/image_raw/compressed',
            1
        )
        self.vel_pub = self.create_publisher(
            Twist,
            '/cmd_vel',
            1
        )

        # Subscribers
        self.image_sub = self.create_subscription(
            CompressedImage,
            '/camera/image/compressed',
            self.image_callback,
            1
        )

        self.aruco_sub = self.create_subscription(
            ArucoDetection,
            '/aruco_detections',
            self.aruco_callback,
            10
        )

        # OpenCV-vindu
        cv2.namedWindow('window', cv2.WINDOW_AUTOSIZE)

        # Lagring av detekte markører:
        # fra ArUcoDetection: id -> pose (3D, brukes ikke lenger til styring, men fint å ha)
        self.detected_markers_pose = {}  # marker_id -> pose
        # fra vårt eget bilde-detection: id -> (cx, cy) i piksler
        self.marker_pixels = {}          # marker_id -> (center_x, center_y)

        # State machine
        self.state = 'scan'  # 'scan', 'go_to_marker', 'hold_marker', 'done'
        self.scan_duration = 30.0  # sekunder å spinne og samle ID-er
        self.scan_start_time = self.get_clock().now()

        self.marker_order = []   # sortert liste med marker IDs
        self.current_index = 0   # hvilken ID i marker_order vi er på
        self.hold_start_time = None  # tid vi begynte å holde en marker
        self.hold_duration = 2.0  # sekunder å holde per marker

        # Bildestørrelse (for å vite midten)
        self.image_width = None

        # ArUco-detector
        self.aruco_dict = aruco.getPredefinedDictionary(ARUCO_DICT)
        self.aruco_params = aruco.DetectorParameters_create()

        # Timer som styrer bevegelsen (twist)
        self.control_timer = self.create_timer(0.1, self.control_loop)

        self.get_logger().info(
            'ImageFeature node started. Subscribed to /camera/image/compressed and /aruco_detections'
        )

    # ====== CALLBACK: kamera-bilde ======
    def image_callback(self, ros_data: CompressedImage):
        """Callback for incoming compressed images"""
        if VERBOSE:
            self.get_logger().info(f'Received image of type: {ros_data.format}')

        # Convert ROS2 CompressedImage to OpenCV
        np_arr = np.frombuffer(ros_data.data, np.uint8)
        image_np = cv2.imdecode(np_arr, cv2.IMREAD_COLOR)

        if image_np is None:
            return

        # Oppdater bildestørrelse
        h, w, _ = image_np.shape
        self.image_width = w
        center = (w // 2, h // 2)

        # === Kjør egen ArUco-detection på bildet ===
        # Dette gir oss hjørnene (piksel-koordinater) og ID-er
        corners, ids, _ = aruco.detectMarkers(
            image_np,
            self.aruco_dict,
            parameters=self.aruco_params
        )

        # Tøm piksel-dict, fyll på med det vi ser i dette bildet
        self.marker_pixels.clear()

        if ids is not None:
            ids = ids.flatten()
            for marker_id, corner in zip(ids, corners):
                # corner shape: (1,4,2) -> vi tar ut og flater det
                pts = corner[0]  # (4,2)
                cx = int(np.mean(pts[:, 0]))
                cy = int(np.mean(pts[:, 1]))
                self.marker_pixels[int(marker_id)] = (cx, cy)

        # Tekst om state
        cv2.putText(
            image_np,
            f"State: {self.state}",
            (10, 30),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.8,
            (0, 255, 0),
            2,
        )

        # Hvis vi har target marker, vis ID-en og tegn rød sirkel rundt den
        target_id = self.get_current_target_id()
        if target_id is not None and target_id in self.marker_pixels:
            cx, cy = self.marker_pixels[target_id]
            cv2.putText(
                image_np,
                f"Target marker ID: {target_id}",
                (10, 60),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.8,
                (0, 255, 255),
                2,
            )
            # 🔴 RØD SIRKEL RUNDT MARKEREN (midtpunktet)
            cv2.circle(image_np, (cx, cy), 25, (0, 0, 255), 3)

        # Du kan også tegne rektangler rundt alle markører for debug
        if ids is not None:
            aruco.drawDetectedMarkers(image_np, corners, ids)

        # Show processed image
        cv2.imshow('window', image_np)
        cv2.waitKey(1)

        # Publish processed image as compressed
        compressed_msg = CompressedImage()
        compressed_msg.header = ros_data.header
        compressed_msg.format = "jpeg"
        compressed_msg.data = np.array(cv2.imencode('.jpg', image_np)[1]).tobytes()
        self.image_pub.publish(compressed_msg)

    # ====== CALLBACK: ArUco-detections ======
    def aruco_callback(self, msg: ArucoDetection):
        """Saving all the marker seen, at last pose (3D)"""
        for m in msg.markers:
            self.detected_markers_pose[m.marker_id] = m.pose

    # ====== Hjelpefunksjon ======
    def get_current_target_id(self):
        if self.state in ('go_to_marker', 'hold_marker', 'done') and \
                0 <= self.current_index < len(self.marker_order):
            return self.marker_order[self.current_index]
        return None

    # ====== Kontroll-loop: bestemmer twist basert på state ======
    def control_loop(self):
        now = self.get_clock().now().nanoseconds / 1e9  # sekunder (float)
        twist = Twist()

        # --- STATE: SCAN ---
        if self.state == 'scan':
            elapsed = now - (self.scan_start_time.nanoseconds / 1e9)
            # Roter konstant mens vi "scanner" rommet
            twist.angular.z = 0.5

            if elapsed >= self.scan_duration:
                # Ferdig å scanne -> lag sortert liste med IDs
                if len(self.detected_markers_pose) == 0 and len(self.marker_pixels) == 0:
                    self.get_logger().warn("No marker found during scan, keep scanning!")
                    # restart scan
                    self.scan_start_time = self.get_clock().now()
                else:
                    # Ta union av IDs vi har sett via detection og pose
                    ids_from_pose = set(self.detected_markers_pose.keys())
                    ids_from_pixels = set(self.marker_pixels.keys())
                    all_ids = ids_from_pose.union(ids_from_pixels)
                    self.marker_order = sorted(all_ids)
                    self.current_index = 0
                    self.state = 'go_to_marker'
                    self.get_logger().info(f"Scan complete, found markers: {self.marker_order}")
                    twist.angular.z = 0.0  # stopp et øyeblikk

        # --- STATE: GO_TO_MARKER ---
        elif self.state == 'go_to_marker':
            target_id = self.get_current_target_id()
            if target_id is None:
                # Ingen flere markører
                self.get_logger().info("All markers visited. Stop.")
                self.state = 'done'
                twist.angular.z = 0.0
            else:
                # Har vi piksel-posisjon for denne markøren?
                if self.image_width is None or target_id not in self.marker_pixels:
                    # Ikke sett denne markøren nylig -> roter rolig for å lete
                    twist.angular.z = 0.5
                else:
                    cx, _ = self.marker_pixels[target_id]
                    center_x = self.image_width / 2.0
                    error_px = cx - center_x  # >0 = marker til høyre, <0 = til venstre

                    # Enkel P-kontroller på pikselfeil
                    k_pix = 0.006  # tuningsfaktor
                    twist.angular.z = -k_pix * error_px

                    # Hvis nesten midt i bildet -> hold-state
                    if abs(error_px) < 10:  # innen 5 piksler fra sentrum
                        self.get_logger().info(
                            f"Marker {target_id} centered in image. Holding position for {self.hold_duration} s"
                        )
                        self.state = 'hold_marker'
                        self.hold_start_time = now
                        twist.angular.z = 0.0

        # --- STATE: HOLD_MARKER ---
        elif self.state == 'hold_marker':
            # Bare hold rolig (ingen rotasjon)
            twist.angular.z = 0.0
            if self.hold_start_time is None:
                self.hold_start_time = now

            if now - self.hold_start_time >= self.hold_duration:
                # Videre til neste markør
                self.current_index += 1
                if self.current_index >= len(self.marker_order):
                    self.get_logger().info("All markers visited. Stop.")
                    self.state = 'done'
                else:
                    next_id = self.marker_order[self.current_index]
                    self.get_logger().info(f"Going to next marker with ID {next_id}")
                    self.state = 'go_to_marker'

        # --- STATE: DONE ---
        elif self.state == 'done':
            twist.angular.z = 0.0  # stå stille

        # Publiser twist i alle tilfeller
        self.vel_pub.publish(twist)


def main(args=None):
    rclpy.init(args=args)
    node = ImageFeature()
    try:
        rclpy.spin(node)
    except KeyboardInterrupt:
        node.get_logger().info("Shutting down ImageFeature node")
    finally:
        node.destroy_node()
        cv2.destroyAllWindows()
        rclpy.shutdown()


if __name__ == '__main__':
    main()
