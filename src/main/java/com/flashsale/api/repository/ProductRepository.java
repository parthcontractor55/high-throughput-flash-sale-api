package com.flashsale.api.repository;

import com.flashsale.api.model.Product;
import org.springframework.data.jpa.repository.JpaRepository;

public interface ProductRepository extends JpaRepository<Product, Long> {
    // Basic CRUD operations are inherited automatically from JpaRepository!
}
