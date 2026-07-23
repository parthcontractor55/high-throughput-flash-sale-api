package com.flashsale.api.service;

import com.flashsale.api.exception.OutOfStockException;
import com.flashsale.api.exception.ResourceNotFoundException;
import com.flashsale.api.model.Order;
import com.flashsale.api.model.Product;
import com.flashsale.api.repository.OrderRepository;
import com.flashsale.api.repository.ProductRepository;
import jakarta.transaction.Transactional;
import lombok.AllArgsConstructor;
import lombok.NoArgsConstructor;
import lombok.RequiredArgsConstructor;
import org.springframework.stereotype.Service;

import java.time.LocalDateTime;

//@NoArgsConstructor
@RequiredArgsConstructor
@Service
public class OrderService {
    private final OrderRepository orderRepository;
    private final ProductRepository productRepository;

    @Transactional
    public Order createOrder(Long userId, Long productId, Integer quantity){
        Product product = productRepository.findById(productId)
                .orElseThrow(()->new ResourceNotFoundException("Product not found!"));

        if (product.getStockCount()<quantity){
            throw new OutOfStockException("Product is out of stock!");
        }

        product.setStockCount(product.getStockCount()-quantity);
        productRepository.save(product);

        Order order = new Order(
                null,                   // id (database handles this automatically)
                userId,                 // userId
                productId,              // productId
                quantity,               // quantity
                "COMPLETED",            // status
                LocalDateTime.now()     // createdAt
        );

        return orderRepository.save(order);  // 1. Save it and capture the database-updated version
                                                  //  Order savedOrder = orderRepository.save(order);

                                            // 2. Return the one that actually has the database ID!
                                                   // return savedOrder;

    }

}
