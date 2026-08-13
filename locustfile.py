from locust import HttpUser, task, between


class ApiUser(HttpUser):
    wait_time = between(1, 3)

    def on_start(self):
        # Login
        response = self.client.post(
            "/api/accounts/login/",
            json={
                "company_code": "apocorp",
                "username": "employee1",
                "password": "securepass",
            },
        )

        if response.status_code != 200:
            print("LOGIN FAILED:", response.status_code, response.text)
            return

        data = response.json()

        # Store authentication information
        self.access_token = data["access"]
        self.tenant_id = data["tenant_id"]

        # Send authentication + tenant headers
        self.client.headers.update({
            "Authorization": f"Bearer {self.access_token}",
            "X-Tenant-ID": str(self.tenant_id),
        })

        print("LOGIN SUCCESS")
        print("Tenant:", self.tenant_id)
        print("Role:", data.get("role"))

    @task(3)
    def get_enquiries(self):
        with self.client.get(
            "/api/enquiries/",
            name="GET Enquiries",
            catch_response=True
        ) as response:

            if response.status_code != 200:
                response.failure(
                    f"{response.status_code}: {response.text[:500]}"
                )

    @task(2)
    def get_customers(self):
        with self.client.get(
            "/api/customers/",
            name="GET Customers",
            catch_response=True
        ) as response:

            if response.status_code != 200:
                response.failure(
                    f"{response.status_code}: {response.text[:500]}"
                )

    @task(2)
    def get_quotations(self):
        with self.client.get(
            "/api/quotations/",
            name="GET Quotations",
            catch_response=True
        ) as response:

            if response.status_code != 200:
                response.failure(
                    f"{response.status_code}: {response.text[:500]}"
                )

    @task(2)
    def get_oa(self):
        with self.client.get(
            "/api/orders/oa/",
            name="GET OA",
            catch_response=True
        ) as response:

            if response.status_code != 200:
                response.failure(
                    f"{response.status_code}: {response.text[:500]}"
                )

    @task(2)
    def get_orders(self):
        with self.client.get(
            "/api/orders/",
            name="GET Orders",
            catch_response=True
        ) as response:

            if response.status_code != 200:
                response.failure(
                    f"{response.status_code}: {response.text[:500]}"
                )