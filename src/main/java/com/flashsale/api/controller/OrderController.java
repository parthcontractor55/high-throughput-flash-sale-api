package com.flashsale.api.controller;

import com.flashsale.api.dto.CreateOrderRequest;
import com.flashsale.api.model.Order;
import com.flashsale.api.service.OrderService;
import jakarta.validation.Valid;
import lombok.RequiredArgsConstructor;
import org.springframework.http.HttpStatus;
import org.springframework.http.ResponseEntity;
import org.springframework.stereotype.Controller;
import org.springframework.web.bind.annotation.*;

@RestController
@RequestMapping("/api/orders")
@RequiredArgsConstructor
public class OrderController {

    private final OrderService orderService;

//    @PostMapping
//    public Order createOrder(
//            @RequestParam Long userId,
//            @RequestParam Long productId,
//            @RequestParam Integer quantity) {
//
//        return orderService.createOrder(userId, productId, quantity);
//    }

    @PostMapping
    public ResponseEntity<Order> createOrder(@Valid @RequestBody CreateOrderRequest request){

        Order order = orderService.createOrder(
                request.getUserId(),
                request.getProductId(),
                request.getQuantity()
        );
        return new ResponseEntity<>(order, HttpStatus.CREATED);
    }
}
