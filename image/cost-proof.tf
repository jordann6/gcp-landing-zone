# Throwaway, never merged or applied: proves the cost gate blocks an expensive change.
resource "google_compute_instance" "cost_proof" {
  name         = "cost-proof"
  machine_type = "n2-standard-32"
  zone         = "us-central1-a"

  boot_disk {
    initialize_params {
      image = "debian-cloud/debian-12"
    }
  }

  network_interface {
    network = "default"
  }
}
